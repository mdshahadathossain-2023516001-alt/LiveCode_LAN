"""GUI tests: real windows, a real server, and edits made through the text widget.

All windows live in one thread here, so pump() lets each of them do its work.
Skipped on computers without a screen.
"""

import gc
import io
import random
import threading
import time
import tkinter as tk
import unittest
from tkinter import font

from client.client_document import ClientDocument
from common import ot
from common.logger import Logger
from common.ot import Delete, Insert
from gui.app import App, JoinScreen, MainScreen
from gui.editor import BACKGROUND, READ_ONLY
from gui.undo import UndoHistory
from tests.helpers import HOST, ServerTestCase

FILE = "main.py"


class ViewTest(unittest.TestCase):
    """The window lags behind the core. Edits made on the older text must still
    end up in the right place. No windows needed."""

    def test_view_and_core_stay_in_step(self):
        for seed in range(300):
            rng = random.Random(seed)
            doc = ClientDocument("f")
            doc.load_snapshot(0, "0123456789")
            view = doc.attach_view()
            server = doc.text
            for _ in range(40):
                action = rng.random()
                if action < 0.4:                                  # a remote edit arrives
                    op = self.random_op(rng, server, "b")
                    server = ot.apply(server, op)
                    # Without unsent edits in between: pretend the server has ours already.
                    doc.inflight, doc.buffer = [], []
                    doc.text = server
                    doc.unseen.append(op)
                elif action < 0.8:                                # a key press in the window
                    op = self.random_op(rng, view, "a")
                    view = ot.apply(view, op)
                    doc.edit(op)
                    server = doc.text
                else:                                             # the window catches up
                    text, ops = doc.take_unseen()
                    self.assertIsNone(text)
                    for op in ops:
                        view = ot.apply(view, op)
                    self.assertEqual(view, doc.text)
            for op in doc.take_unseen()[1]:
                view = ot.apply(view, op)
            self.assertEqual(view, doc.text, f"seed {seed}")

    @staticmethod
    def random_op(rng, text, user):
        if len(text) > 3 and rng.random() < 0.5:
            pos = rng.randrange(len(text))
            return Delete(pos, rng.randint(1, min(4, len(text) - pos)), user)
        return Insert(rng.randint(0, len(text)), rng.choice(["x", "yy", "z\n"]), user)

    def test_snapshot_makes_the_view_reload(self):
        doc = ClientDocument("f")
        doc.load_snapshot(0, "old")
        doc.attach_view()
        doc.load_snapshot(9, "new")
        with self.assertRaises(ValueError):
            doc.edit(Insert(0, "x", "a"))
        self.assertEqual(doc.take_unseen(), ("new", []))
        doc.edit(Insert(0, "x", "a"))
        self.assertEqual(doc.text, "xnew")


class UndoTest(unittest.TestCase):
    def setUp(self):
        self.history, self.text = UndoHistory(), ""

    def own(self, op, **options):
        self.history.record(op, self.text, **options)
        self.text = ot.apply(self.text, op)

    def remote(self, op):
        self.history.remote(op)
        self.text = ot.apply(self.text, op)

    def run_step(self, step):
        ops = step(self.text)
        for op in ops:
            self.text = ot.apply(self.text, op)
        return bool(ops)

    def test_words_are_steps(self):
        for pos, char in enumerate("one two"):
            self.own(Insert(pos, char, "a"))
        self.run_step(self.history.undo)
        self.assertEqual(self.text, "one ")
        self.run_step(self.history.redo)
        self.assertEqual(self.text, "one two")

    def test_undo_leaves_the_work_of_others_alone(self):
        self.own(Insert(0, "mine", "a"))
        self.remote(Insert(2, "THEIRS", "b"))
        self.remote(Insert(0, ">", "b"))
        self.assertEqual(self.text, ">miTHEIRSne")
        self.run_step(self.history.undo)
        self.assertEqual(self.text, ">THEIRS")
        self.run_step(self.history.redo)
        self.assertEqual("".join(c for c in self.text if c.islower()), "mine")

    def test_random_undo_everything(self):
        """Whatever others do, undoing all our edits leaves none of our letters,
        and redoing works on the changed text."""
        for seed in range(300):
            rng = random.Random(seed)
            self.setUp()
            for _ in range(30):
                if rng.random() < 0.5:
                    self.own(Insert(rng.randint(0, len(self.text)), "a" * rng.randint(1, 3), "a"))
                elif self.text and rng.random() < 0.3:
                    pos = rng.randrange(len(self.text))
                    self.remote(Delete(pos, rng.randint(1, len(self.text) - pos), "b"))
                else:
                    self.remote(Insert(rng.randint(0, len(self.text)), "B", "b"))
            before = self.text
            while self.run_step(self.history.undo):
                pass
            self.assertNotIn("a", self.text)
            while self.run_step(self.history.redo):
                pass
            self.assertEqual(sorted(self.text), sorted(before))


class WindowTestCase(ServerTestCase):
    def setUp(self):
        try:
            tk.Tk().destroy()
        except tk.TclError as exc:
            self.skipTest(f"no screen: {exc}")
        super().setUp()
        self.apps = []
        self.callback_errors = []
        # The server's threads run in this process too, and they must never be the
        # ones that free a window. So collect garbage here, after each test.
        gc.disable()
        self.addCleanup(gc.enable)
        self.addCleanup(gc.collect)

    def window(self, name, server=None, wait=True, visible=False):
        """Hidden windows work the same way, but nothing is drawn, which takes most
        of the time. Tests that are about drawing need visible=True."""
        root = tk.Tk()
        if not visible:
            root.withdraw()
        app = App(root, HOST, (server or self.server).port, name, logger=Logger(name, io.StringIO()),
                  debug_faults=True)
        root.report_callback_exception = lambda *error: self.callback_errors.append(error)
        self.apps.append(app)
        self.addCleanup(self.close, app)
        app.screen.submit()
        if wait:
            self.wait(lambda: isinstance(app.screen, MainScreen) and FILE in app.screen.editors)
            app.client._reconnect_delay = 0.2
        return app

    def close(self, app):
        if app in self.apps:
            self.apps.remove(app)
            app.close()

    def tearDown(self):
        self.assertEqual(self.callback_errors, [])

    def pump(self):
        for app in self.apps:
            app.root.update()

    def wait(self, condition, timeout=8):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "waited too long")
            self.pump()
            time.sleep(0.002)

    def assertAllMatch(self, apps, file=FILE):
        document = self.server.session.documents[file]
        self.wait(lambda: all(a.client.is_settled(file)
                              and a.screen.editors[file].content == document.text for a in apps))
        for app in apps:
            self.assertEqual(app.screen.editors[file].text.get("1.0", "end - 1 chars"), document.text)

    @staticmethod
    def editor(app, file=FILE):
        return app.screen.editors[file]

    @staticmethod
    def notice(app):
        return app.screen._shown_notice[0]

    def button(self, parent, text):
        """Click the button with this text, wherever it is inside `parent`."""
        for child in parent.winfo_children():
            if child.winfo_class() in ("TButton", "TCheckbutton") and str(child["text"]) == text:
                child.invoke()
                return
            if child.winfo_children():
                try:
                    return self.button(child, text)
                except LookupError:
                    pass
        raise LookupError(f"no button {text!r}")


class EditorWindowTest(WindowTestCase):
    def test_typing_shows_up_in_the_other_window(self):
        a, b = self.window("a"), self.window("b")
        self.editor(a).text.insert("insert", "def f():\n    pass")
        self.assertAllMatch([a, b])
        self.editor(b).text.delete("1.0", "2.0")
        self.assertAllMatch([a, b])
        self.assertEqual(self.editor(a).content, "    pass")

    def edit_at_random(self, seed, edits, visible=False):
        """The windows are updated at different moments, so they often edit an old text."""
        rng = random.Random(seed)
        apps = [self.window(name, visible=visible) for name in "abc"]
        for _ in range(edits):
            app = rng.choice(apps)
            editor, action = self.editor(app), rng.random()
            length = len(editor.content)
            if action < 0.5:
                text = rng.choice(["x", "hello ", "\n", "😀", "ক", "a😀b\nc"])
                editor.text.insert(editor._index(rng.randint(0, length)), text)
            elif action < 0.75 and length:
                pos = rng.randrange(length)
                editor.text.delete(editor._index(pos), editor._index(min(length, pos + 3)))
            elif action < 0.85:
                rng.choice([editor.undo, editor.redo])()
            if rng.random() < 0.3:
                rng.choice(apps).root.update()
        self.assertAllMatch(apps)
        self.assertGreater(self.server.session.documents[FILE].version, edits / 2)

    def test_random_edits_1(self):
        self.edit_at_random(1, 500)

    def test_random_edits_2(self):
        self.edit_at_random(2, 500)

    def test_random_edits_3(self):
        self.edit_at_random(3, 500)

    def test_random_edits_in_visible_windows(self):
        self.edit_at_random(4, 150, visible=True)

    def test_two_people_typing_at_the_same_spot_do_not_mix_letters(self):
        a, b = self.window("a"), self.window("b")
        for x, y in zip("AAAAAAAA", "bbbbbbbb"):
            self.editor(a).text.insert("insert", x)
            self.editor(b).text.insert("insert", y)
            for _ in range(5):
                self.pump()
                time.sleep(0.005)
        self.assertAllMatch([a, b])
        self.assertIn(self.editor(a).content, ("AAAAAAAAbbbbbbbb", "bbbbbbbbAAAAAAAA"))

    def test_keys(self):
        a = self.window("a")
        editor = self.editor(a)
        editor.text.insert("insert", "if x:")
        editor.text.event_generate("<<Copy>>")                    # nothing selected: no error
        editor._on_return(None)
        self.assertEqual(editor.content, "if x:\n    ")
        self.pump()                                               # a new undo step begins
        editor.text.insert("insert", "y")
        self.pump()
        editor._on_return(None)
        self.assertEqual(editor.content, "if x:\n    y\n    ")
        self.pump()
        editor._on_tab(None)
        self.assertEqual(editor.content, "if x:\n    y\n        ")
        self.pump()
        editor.undo()
        editor.undo()
        self.assertEqual(editor.content, "if x:\n    y")
        editor.redo()
        self.assertEqual(editor.content, "if x:\n    y\n    ")
        self.assertAllMatch([a])

    def test_emoji(self):
        a, b = self.window("a"), self.window("b")
        text = self.editor(a).text
        text.insert("insert", "\ud83d")                           # Windows may send two halves
        text.insert("insert", "\ude00")
        text.insert("insert", "x")
        self.assertAllMatch([a, b])
        self.assertEqual(self.editor(b).content, "😀x")
        text.delete("1.0")
        self.assertAllMatch([a, b])
        self.assertEqual(self.editor(b).content, "x")

    def test_cursor_of_the_other_user(self):
        a, b = self.window("a"), self.window("b", visible=True)
        self.editor(a).text.insert("insert", "one\ntwo")
        self.assertAllMatch([a, b])
        self.editor(a).text.mark_set("insert", "1.2")
        self.wait(lambda: "a" in self.editor(b)._cursors
                  and self.editor(b).text.index(self.editor(b)._cursors["a"][0]) == "1.2")
        self.assertNotIn("b", self.editor(b)._cursors)            # not our own
        line, name = self.editor(b)._cursors["a"][1:3]
        self.wait(lambda: line.winfo_ismapped() and name.winfo_ismapped())
        text = self.editor(b).text
        self.assertEqual((line.winfo_rootx() - text.winfo_rootx() + 1, line.winfo_rooty() - text.winfo_rooty()),
                         text.bbox("1.2")[:2])
        self.close(a)
        self.wait(lambda: not self.editor(b)._cursors)

    def test_typing_while_offline(self):
        a, b = self.window("a"), self.window("b")
        a.client._reconnect_delay = 1
        a.client.inject_fault("kill")
        self.wait(lambda: "Connection lost" in self.notice(a))
        self.editor(a).text.insert("insert", "offline ")
        self.editor(b).text.insert("insert", "online ")
        self.wait(lambda: a.client.connected)
        self.assertAllMatch([a, b])
        self.assertEqual(sorted(self.editor(a).content.split()), ["offline", "online"])
        self.wait(lambda: self.notice(a) == "")


class SessionWindowTest(WindowTestCase):
    def test_viewer_asks_and_owner_allows(self):
        server = self.start_server(mode="restricted")
        owner, viewer = self.window("Owner", server), self.window("Viewer", server)
        self.editor(viewer).text.insert("insert", "x")
        self.assertEqual(self.editor(viewer).content, "")         # refused, and nothing is shown
        self.button(viewer.screen, "Ask to edit")
        self.assertIn("Waiting", self.notice(viewer))
        self.wait(lambda: self.notice(owner) == "Viewer wants to edit.")
        self.button(owner.screen, "Allow")
        self.wait(lambda: viewer.client.role == "EDITOR" and self.notice(viewer) == "")
        self.editor(viewer).text.insert("insert", "now")
        self.wait(lambda: self.editor(owner).content == "now")
        self.button(owner.screen, "Stop editing")
        self.wait(lambda: "not edit" in self.notice(viewer))

    def test_owner_says_no(self):
        server = self.start_server(mode="restricted")
        owner, viewer = self.window("Owner", server), self.window("Viewer", server)
        self.button(viewer.screen, "Ask to edit")
        self.wait(lambda: "wants to edit" in self.notice(owner))
        self.button(owner.screen, "Not now")
        self.wait(lambda: "said no" in self.notice(viewer))
        self.assertEqual(self.notice(owner), "")

    def test_mode_switch(self):
        owner, other = self.window("Owner"), self.window("Other")
        self.button(owner.screen, "New people can edit")
        self.wait(lambda: str(other.screen._mode_label["text"]) == "New people can only read")
        self.assertEqual(self.server.session.mode, "restricted")

    def test_new_file_and_added_file(self):
        a, b = self.window("a"), self.window("b")
        a.screen._create("util.py", "x = 1\n")
        self.wait(lambda: a.screen.current == "util.py" and "util.py" in a.screen.editors)
        self.wait(lambda: b.screen._file_list.exists("util.py"))
        self.assertEqual(b.screen.current, FILE)                  # others stay where they are
        b.screen._select("util.py")
        self.wait(lambda: "util.py" in b.screen.editors)
        self.assertAllMatch([a, b], "util.py")
        self.assertEqual(self.editor(b, "util.py").content, "x = 1\n")
        a.screen._create("UTIL.py", "")
        self.assertIn("exists already", self.notice(a))
        a.screen._create("../x", "")
        self.assertIn("can't be used", self.notice(a))

    def test_added_file_never_ends_up_in_the_file_of_someone_else(self):
        a, b = self.window("a"), self.window("b")
        a.screen._create("same.py", "from a")
        b.screen._create("same.py", "from b")
        self.wait(lambda: all("same.py" in app.screen.editors for app in (a, b)))
        self.assertAllMatch([a, b], "same.py")
        self.assertIn(self.editor(a, "same.py").content, ("from a", "from b"))

    def test_join_again(self):
        app = self.window("a")
        old_client = app.client
        app.show_join()
        self.assertIsInstance(app.screen, JoinScreen)
        # Everything that Python would later free through Tk is gone already.
        # Only the old screen could own such objects, there is no other window.
        left = [obj for obj in gc.get_objects() if isinstance(obj, tk.Variable)
                or isinstance(obj, font.Font) and obj.delete_font]
        self.assertEqual(left, [])
        self.assertEqual(app.root.bind("<Control-s>"), "")        # nothing to save here
        self.wait(lambda: old_client.state == "closed" and old_client._link.reason is not None)
        app.screen.submit()
        self.wait(lambda: isinstance(app.screen, MainScreen) and FILE in app.screen.editors)

    def test_chat(self):
        a, b = self.window("a"), self.window("b")
        a.screen._chat_entry.insert(0, "hello")
        a.screen._send_chat()
        self.wait(lambda: b.screen._chat.get("1.0", "end").strip() == "a: hello")

    def test_clicks_while_offline_are_sent_later(self):
        a, b = self.window("a"), self.window("b")
        a.client._reconnect_delay = 1
        a.client.inject_fault("kill")
        self.wait(lambda: "Connection lost" in self.notice(a))
        a.screen._chat_entry.insert(0, "sent offline")
        self.button(a.screen, "Send")
        self.button(a.screen, "New people can edit")
        self.assertTrue(a.screen._mode_value.get())               # not confirmed yet
        self.wait(lambda: b.client.mode == "restricted" and not a.screen._mode_value.get())
        self.wait(lambda: "sent offline" in a.screen._chat.get("1.0", "end"))
        self.assertEqual(b.screen._chat.get("1.0", "end").count("sent offline"), 1)

    def test_join_problems_are_explained(self):
        self.window("a")
        second = self.window("a", wait=False)
        self.wait(lambda: "Someone else is using this name" in str(second.screen._problem["text"]))
        self.assertIsInstance(second.screen, JoinScreen)
        port = second.screen._fields["port"]
        port.delete(0, "end")
        port.insert(0, "abc")
        second.screen.submit()
        self.assertIn("port must be a number", str(second.screen._problem["text"]))


class LogPanelTest(WindowTestCase):
    @staticmethod
    def toggle(app):
        """View -> Show network log"""
        menu = app.root.nametowidget(app.root["menu"])
        view = menu.nametowidget(menu.entrycget("View", "menu"))
        view.invoke("Show network log")

    @staticmethod
    def lines(app):
        return app.screen._log_panel.text.get("1.0", "end-1c").splitlines()

    @staticmethod
    def logged(app):
        """What went to the console (here: to a StringIO)."""
        return app.client._log._stream.getvalue().splitlines()

    def test_panel_shows_the_same_lines_as_the_console(self):
        a, b = self.window("a"), self.window("b")
        self.editor(b).text.insert("insert", "hello")
        self.assertAllMatch([a, b])
        self.wait(lambda: self.lines(a) == self.logged(a))
        self.assertIn("connecting to", self.lines(a)[0])          # also from before the join
        self.assertRegex(self.lines(a)[-1], r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}\] \[a\] \[OP")

    def test_view_menu(self):
        app = self.window("a", visible=True)
        panel = app.screen._log_panel
        self.assertFalse(panel.winfo_ismapped())
        self.toggle(app)
        self.wait(panel.winfo_ismapped)
        self.assertGreater(panel.winfo_rooty(), app.screen._panes.winfo_rooty())
        self.assertEqual(str(panel.text["state"]), "disabled")
        self.toggle(app)
        self.wait(lambda: not panel.winfo_ismapped())

    def test_only_the_last_200_lines(self):
        app = self.window("a")
        for number in range(500):
            app.client._log.log("INFO", f"line {number}")
        self.wait(lambda: self.lines(app)[-1].endswith("line 499"))
        self.assertEqual(len(self.lines(app)), 200)
        self.assertEqual(self.lines(app), self.logged(app)[-200:])

    def test_reading_older_lines_is_not_disturbed(self):
        app = self.window("a", visible=True)
        self.toggle(app)
        for number in range(100):
            app.client._log.log("INFO", f"line {number}")
        text = app.screen._log_panel.text
        self.wait(lambda: self.lines(app)[-1].endswith("line 99") and text.yview()[1] == 1)
        text.yview_moveto(0)
        app.client._log.log("INFO", "one more")
        self.wait(lambda: self.lines(app)[-1].endswith("one more"))
        self.assertEqual(text.yview()[0], 0)

    def test_network_threads_never_touch_the_panel(self):
        app = self.window("a")
        threads, add = set(), app.screen._log_panel.add
        app.screen._log_panel.add = lambda line: (threads.add(threading.current_thread()), add(line))
        self.editor(self.window("b")).text.insert("insert", "x")
        self.wait(lambda: self.lines(app) == self.logged(app) and threads)
        self.assertEqual(threads, {threading.current_thread()})


class StatusBarTest(WindowTestCase):
    @staticmethod
    def status(app):
        return [part.strip() for part in str(app.screen._status["text"]).split("|")]

    def test_version_role_and_rtt(self):
        server = self.start_server(heartbeat=0.2, mode="restricted")
        owner, viewer = self.window("Owner", server), self.window("Viewer", server)
        self.wait(lambda: self.status(viewer)[2:4] == ["v0", "VIEWER"])
        self.editor(owner).text.insert("insert", "x")
        self.wait(lambda: self.status(owner)[2:4] == ["v1", "OWNER"])
        self.wait(lambda: self.status(viewer)[2] == "v1")
        self.wait(lambda: all(app.client.rtt_ms is not None for app in (owner, viewer)))
        self.wait(lambda: all(self.status(app)[4].endswith(" ms") for app in (owner, viewer)))
        owner.client.grant("Viewer")
        self.wait(lambda: self.status(viewer)[3] == "EDITOR")


class PersonMenuTest(WindowTestCase):
    def right_click(self, app, name):
        """Right-click the name in the People list. Returns {menu text: state}, or None
        if no menu opened. The popup itself would wait for the mouse, so it is replaced."""
        opened = []
        menu = app.screen._person_menu
        menu.tk_popup = lambda x, y: opened.append(True)
        [label] = [child for child in app.screen._people.winfo_children()
                   if child.winfo_class() == "TLabel" and str(child["text"]).split(" (")[0] == name]
        label.event_generate("<Button-3>")
        app.root.update()
        if not opened:
            return None
        return {menu.entrycget(n, "label"): menu.entrycget(n, "state") for n in range(menu.index("end") + 1)}

    @staticmethod
    def people(app):
        """The texts in the People list, as drawn."""
        return [str(child["text"]) for child in app.screen._people.winfo_children()
                if child.winfo_class() in ("TLabel", "TButton")]

    def test_owner_makes_someone_read_only_and_back(self):
        owner, other = self.window("Owner"), self.window("Other")
        self.wait(lambda: self.people(owner) == ["Owner (you)", "owner", "Other", "Stop editing"])
        self.assertEqual(self.right_click(owner, "Other"),
                         {"Allow editing": "disabled", "Make read-only": "normal"})
        owner.screen._person_menu.invoke("Make read-only")
        self.wait(lambda: self.people(owner)[-1] == "Allow editing" and other.client.role == "VIEWER")
        self.assertEqual(self.right_click(owner, "Other"),
                         {"Allow editing": "normal", "Make read-only": "disabled"})
        owner.screen._person_menu.invoke("Allow editing")
        self.wait(lambda: self.people(owner)[-1] == "Stop editing" and other.client.role == "EDITOR")

    def test_no_menu_for_yourself_or_if_you_are_not_the_owner(self):
        owner, other, third = self.window("Owner"), self.window("Other"), self.window("Third")
        self.wait(lambda: all("Third" in " ".join(self.people(app)) for app in (owner, other)))
        self.assertIsNone(self.right_click(owner, "Owner"))
        self.assertIsNotNone(self.right_click(owner, "Third"))
        for name in ("Owner", "Other", "Third"):
            self.assertIsNone(self.right_click(other, name))
        # When the owner leaves, the next one gets the menu.
        self.close(owner)
        self.wait(lambda: self.people(other) == ["Other (you)", "owner", "Third", "Stop editing"])
        self.assertIsNotNone(self.right_click(other, "Third"))
        self.assertIsNone(self.right_click(third, "Other"))


class ReadOnlyLookTest(WindowTestCase):
    def test_viewer_sees_a_grey_page_with_a_label(self):
        server = self.start_server(mode="restricted")
        owner, viewer = self.window("Owner", server), self.window("Viewer", server, visible=True)
        editor = self.editor(viewer)
        self.wait(editor._read_only_label.winfo_ismapped)
        self.assertEqual(str(editor.text["background"]), READ_ONLY)
        self.assertEqual(str(self.editor(owner).text["background"]), BACKGROUND)
        self.assertEqual(self.editor(owner)._read_only_label.winfo_manager(), "")
        owner.client.grant("Viewer")
        self.wait(lambda: not editor._read_only_label.winfo_ismapped())
        self.assertEqual(str(editor.text["background"]), BACKGROUND)
        owner.client.revoke("Viewer")
        self.wait(editor._read_only_label.winfo_ismapped)
        self.editor(owner).text.insert("insert", "still updated")
        self.wait(lambda: editor.content == "still updated")


class FlashTest(WindowTestCase):
    @staticmethod
    def flashes(editor):
        return [tag for tag in editor.text.tag_names() if tag.startswith("flash")]

    def test_new_text_of_someone_else_is_highlighted_and_fades(self):
        a, b = self.window("a"), self.window("b")
        self.editor(a).text.insert("insert", "one two")
        self.assertAllMatch([a, b])
        self.wait(lambda: not self.flashes(self.editor(b)))
        self.editor(a).text.insert("1.4", "NEW ")
        editor = self.editor(b)
        self.wait(lambda: self.flashes(editor))
        started = time.monotonic()
        [tag] = self.flashes(editor)
        self.assertEqual(editor.text.get(*editor.text.tag_ranges(tag)), "NEW ")
        color = editor.text.tag_cget(tag, "background")
        self.assertEqual(color, editor._tint(b.screen.color_of("a"), 0.35))
        self.assertEqual(self.flashes(self.editor(a)), [])        # not for our own typing
        self.wait(lambda: editor.text.tag_cget(tag, "background") != color)
        self.assertGreater(time.monotonic() - started, 0.6)
        self.wait(lambda: not self.flashes(editor))
        self.assertLess(time.monotonic() - started, 2.5)
        self.editor(a).text.delete("1.0", "1.4")                  # nothing to highlight
        self.assertAllMatch([a, b])
        self.assertEqual(self.flashes(editor), [])


if __name__ == "__main__":
    unittest.main()
