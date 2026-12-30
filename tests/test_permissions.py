"""Phase 4 tests: roles, edit requests, modes, owner hand-over, files, cursors.

Most tests send messages with client._send() to get around the client's own
checks, because the server must be safe against a client that has none.
"""

import io
import time
import unittest

from common import protocol
from tests.helpers import ServerTestCase, wait_until

FILE = "main.py"


class PermissionTestCase(ServerTestCase):
    options = {}

    def setUp(self):
        self.server_log = io.StringIO()
        self.server = self.start_server(**self.options)

    @property
    def document(self):
        return self.server.session.documents[FILE]

    def client(self, name, **options):
        return self.join(name, open_file=FILE, reconnect_delay=0.1, debug_faults=True, **options)

    def errors(self, client):
        return [d["code"] for kind, d in client.events if kind == "error"]

    def events(self, client, wanted):
        return [d for kind, d in client.events if kind == wanted]

    def assertSoon(self, condition, message=None):
        self.assertTrue(wait_until(condition), message)

    def assertRefused(self, client, code, msg_type, **fields):
        before = len(self.errors(client))
        client._send(msg_type, **fields)
        self.assertSoon(lambda: len(self.errors(client)) > before, "no NACK came")
        self.assertEqual(self.errors(client)[before:], [code])


class RestrictedModeTest(PermissionTestCase):
    options = {"mode": "restricted"}

    def setUp(self):
        super().setUp()
        self.owner, self.viewer = self.client("Owner"), self.client("Viewer")

    def test_viewer_cannot_change_anything(self):
        self.owner.insert(FILE, 0, "safe")
        self.assertSoon(lambda: self.viewer.get_text(FILE) == "safe")     # but can read
        self.assertEqual(self.viewer.role, "VIEWER")
        self.assertRefused(self.viewer, "NOT_ALLOWED", protocol.INSERT,
                           file=FILE, baseVersion=1, pos=0, text="x")
        self.assertRefused(self.viewer, "NOT_ALLOWED", protocol.DELETE,
                           file=FILE, baseVersion=1, pos=0, length=2)
        self.assertRefused(self.viewer, "NOT_ALLOWED", protocol.CREATE_FILE, file="new.py")
        self.assertEqual((self.document.text, self.document.version), ("safe", 1))
        self.assertEqual(list(self.server.session.documents), [FILE])

    def test_client_refuses_before_changing_its_own_text(self):
        for edit in (lambda: self.viewer.insert(FILE, 0, "x"), lambda: self.viewer.delete(FILE, 0, 1)):
            with self.assertRaises(PermissionError):
                edit()
        self.assertEqual(self.viewer.get_text(FILE), "")

    def test_request_and_grant(self):
        third = self.client("Third")
        self.viewer.request_edit()
        self.assertSoon(lambda: self.events(self.owner, "edit_request") == [{"user": "Viewer"}])
        self.assertEqual(self.events(third, "edit_request"), [])          # only the owner is told
        self.owner.grant("viewer")                                        # case doesn't matter
        self.assertSoon(lambda: self.viewer.role == "EDITOR")
        self.viewer.insert(FILE, 0, "thanks")
        self.assertSoon(lambda: self.document.text == "thanks")
        self.assertSoon(lambda: {"user": "Viewer", "role": "EDITOR"} in self.events(third, "role"))
        self.assertEqual({u["user"]: u["role"] for u in third.users()},
                         {"Owner": "OWNER", "Viewer": "EDITOR", "Third": "VIEWER"})

    def test_request_and_deny(self):
        self.viewer.request_edit()
        self.assertSoon(lambda: self.events(self.owner, "edit_request"))
        self.owner.deny("Viewer")
        self.assertSoon(lambda: self.events(self.viewer, "edit_denied"))
        self.assertEqual(self.viewer.role, "VIEWER")
        self.assertRefused(self.owner, "NO_REQUEST", protocol.DENY, user="Viewer")
        self.assertRefused(self.viewer, "NOT_ALLOWED", protocol.INSERT,
                           file=FILE, baseVersion=0, pos=0, text="x")

    def test_only_the_owner_decides(self):
        self.owner.grant("Viewer")
        self.assertSoon(lambda: self.viewer.role == "EDITOR")
        third = self.client("Third")
        for client in (self.viewer, third):                               # an editor and a viewer
            for msg_type in (protocol.GRANT, protocol.DENY, protocol.REVOKE):
                self.assertRefused(client, "NOT_ALLOWED", msg_type, user="Third")
            self.assertRefused(client, "NOT_ALLOWED", protocol.MODE, mode="open")
        self.assertEqual((third.role, self.server.session.mode), ("VIEWER", "restricted"))

    def test_claiming_to_be_someone_else_does_not_help(self):
        self.assertRefused(self.viewer, "NOT_ALLOWED", protocol.INSERT, file=FILE, baseVersion=0,
                           pos=0, text="x", user="Owner", role="OWNER", clientId="c1")

    def test_nonsense_commands(self):
        self.assertRefused(self.owner, "UNKNOWN_USER", protocol.GRANT, user="Nobody")
        self.assertRefused(self.owner, "NOT_ALLOWED", protocol.REVOKE, user="Owner")
        self.assertRefused(self.owner, "BAD_FIELD", protocol.MODE, mode="chaos")
        self.assertRefused(self.owner, "BAD_FIELD", protocol.GRANT)
        self.assertRefused(self.owner, "ALREADY_EDITOR", protocol.REQUEST_EDIT)

    def test_request_waits_for_an_owner_who_is_away(self):
        self.owner._reconnect_delay = 0.5
        self.owner.inject_fault("kill")
        self.assertSoon(lambda: "Owner" not in [u["user"] for u in self.viewer.users()])
        self.viewer.request_edit()
        self.assertSoon(lambda: self.events(self.owner, "edit_request") == [{"user": "Viewer"}])

    def test_role_survives_a_reconnect(self):
        self.owner.grant("Viewer")
        self.assertSoon(lambda: self.viewer.role == "EDITOR")
        self.viewer.inject_fault("kill")
        self.assertSoon(lambda: self.viewer.state == "reconnecting")
        self.assertSoon(lambda: self.viewer.connected)
        self.assertEqual(self.viewer.role, "EDITOR")                      # not VIEWER again


class RevokeAndModeTest(PermissionTestCase):
    def test_revoke_works_immediately(self):
        owner, editor = self.client("Owner"), self.client("Editor")
        editor.insert(FILE, 0, "before")
        self.assertSoon(lambda: self.document.text == "before")
        owner.revoke("Editor")
        self.assertSoon(lambda: editor.role == "VIEWER")
        self.assertRefused(editor, "NOT_ALLOWED", protocol.INSERT,
                           file=FILE, baseVersion=1, pos=0, text="after")
        self.assertEqual(self.document.text, "before")

    def test_revoke_while_typing_rolls_back_what_came_too_late(self):
        owner, editor = self.client("Owner"), self.client("Editor")
        owner.revoke("Editor")
        deadline = time.monotonic() + 10
        with self.assertRaises(PermissionError):                          # the revoke arrives
            while time.monotonic() < deadline:
                editor.insert(FILE, 0, "x")
        self.assertSoon(lambda: not editor._pending and editor.is_settled(FILE))
        self.assertEqual(editor.get_text(FILE), self.document.text)
        self.assertSoon(lambda: owner.get_text(FILE) == self.document.text)

    def test_mode_applies_to_users_who_join_later(self):
        owner, editor = self.client("Owner"), self.client("Editor")
        owner.set_mode("restricted")
        self.assertSoon(lambda: editor.mode == "restricted")
        self.assertEqual(editor.role, "EDITOR")                           # not demoted
        editor.insert(FILE, 0, "still allowed")
        self.assertSoon(lambda: self.document.text == "still allowed")
        self.assertEqual(self.client("Late").role, "VIEWER")
        owner.set_mode("open")
        self.assertSoon(lambda: editor.mode == "open")
        self.assertEqual(self.client("Later").role, "EDITOR")


class OwnerTest(PermissionTestCase):
    options = {"grace": 0.6, "timeout": 1, "heartbeat": 0.3}

    def test_bye_hands_over_to_the_longest_connected_editor(self):
        owner, viewer, first, second = [self.client(n) for n in ("Owner", "Viewer", "First", "Second")]
        owner.revoke("Viewer")                                            # joined earliest, can't edit
        self.assertSoon(lambda: viewer.role == "VIEWER")
        viewer.request_edit()
        self.assertSoon(lambda: self.events(owner, "edit_request"))
        owner.close()
        self.assertSoon(lambda: first.role == "OWNER")
        self.assertSoon(lambda: second.owner == "First" and viewer.owner == "First")
        self.assertSoon(lambda: self.events(first, "edit_request") == [{"user": "Viewer"}])
        first.set_mode("restricted")
        self.assertSoon(lambda: second.mode == "restricted")
        self.assertIn("First is now OWNER (the previous owner left)", self.server_log.getvalue())

    def test_lost_connection_hands_over_only_after_the_grace_period(self):
        owner, editor = self.client("Owner"), self.client("Editor")
        owner._reconnect_delay = 60
        owner.inject_fault("kill")
        self.assertSoon(lambda: len(editor.users()) == 1)
        time.sleep(0.2)
        self.assertEqual(editor.role, "EDITOR")
        self.assertSoon(lambda: editor.role == "OWNER")
        self.assertEqual(self.server.session.owner_id, editor.client_id)

    def test_viewer_takes_over_when_there_is_no_editor(self):
        owner, viewer = self.client("Owner"), self.client("Viewer")
        owner.revoke("Viewer")
        self.assertSoon(lambda: viewer.role == "VIEWER")
        owner.close()
        self.assertSoon(lambda: viewer.role == "OWNER")

    def test_everybody_gone(self):
        self.client("Owner").close()
        self.assertSoon(lambda: not self.server.session.users)
        self.assertEqual(self.client("Next").role, "OWNER")

    def test_named_owner(self):
        server = self.start_server(owner="Riyad", mode="restricted")
        early = self.join("Karim", server)
        early.request_edit()                                              # waits for the owner
        self.assertEqual((early.role, early.owner), ("VIEWER", None))
        early._reconnect_delay = 0.1
        early._link.kill("test")                                          # must not promote Karim
        self.assertSoon(lambda: early.state == "reconnecting")
        self.assertSoon(lambda: early.connected)
        self.assertEqual((early.role, early.owner), ("VIEWER", None))
        riyad = self.join("riyad", server)
        self.assertEqual(riyad.role, "OWNER")
        self.assertSoon(lambda: self.events(riyad, "edit_request") == [{"user": "Karim"}])


class FilesAndCursorsTest(PermissionTestCase):
    def test_create_edit_and_list_files(self):
        a, b = self.client("a"), self.client("b")
        a.create_file("util.py")
        self.assertSoon(lambda: b.files == ["main.py", "util.py"])
        a.open_file("util.py")
        b.open_file("util.py")
        self.assertSoon(lambda: a.is_open("util.py") and b.is_open("util.py"))
        a.insert("util.py", 0, "in util")
        b.insert(FILE, 0, "in main")
        self.assertSoon(lambda: b.get_text("util.py") == "in util" and a.get_text(FILE) == "in main")
        self.assertEqual((a.get_text("util.py"), b.get_text(FILE)), ("in util", "in main"))
        self.assertEqual(self.join("late").files, ["main.py", "util.py"])

    def test_ops_go_only_to_those_who_opened_the_file(self):
        a, b = self.client("a"), self.join("b")
        a.insert(FILE, 0, "x")
        self.assertSoon(lambda: a.is_settled(FILE))
        a.send_chat("done")
        self.assertSoon(lambda: self.events(b, "chat"))
        self.assertNotIn("[OP", b.log_text.getvalue())

    def test_bad_file_names(self):
        a = self.client("a")
        for name in ("", " x.py", "../x.py", "a/b.py", "a\\b.py", "C:x", ".hidden", "a\nb", "x" * 65):
            self.assertRefused(a, "BAD_NAME", protocol.CREATE_FILE, file=name)
        self.assertRefused(a, "FILE_EXISTS", protocol.CREATE_FILE, file="MAIN.py")
        self.assertEqual(list(self.server.session.documents), [FILE])

    def test_cursor_reaches_the_others_without_an_ack(self):
        a, b, elsewhere = self.client("a"), self.client("b"), self.join("elsewhere")
        a.insert(FILE, 0, "hello")
        self.assertSoon(lambda: a.is_settled(FILE))
        a.move_cursor(FILE, 3)
        a.move_cursor(FILE, 999)                                          # clamped to the end
        a.move_cursor(FILE, -1)                                           # these are ignored
        a.move_cursor("nope.py", 0)
        elsewhere.move_cursor(FILE, 1)
        a.send_chat("done")
        self.assertSoon(lambda: self.events(b, "chat") and self.events(elsewhere, "chat"))
        self.assertEqual([(c["user"], c["pos"]) for c in self.events(b, "cursor")], [("a", 3), ("a", 5)])
        self.assertEqual(self.events(a, "cursor") + self.events(elsewhere, "cursor"), [])
        self.assertEqual(self.errors(a), [])

    def test_name_with_spaces_is_the_same_on_both_sides(self):
        """The name breaks ties between equal positions, so it must be identical."""
        a = self.client("  zed ")
        self.assertEqual(a.name, "zed")
        self.assertIn("zed", [u["user"] for u in a.users()])


if __name__ == "__main__":
    unittest.main()
