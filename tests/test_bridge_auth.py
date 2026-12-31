# SPDX-License-Identifier: Apache-2.0
"""The MCP bridge's own token (every request, no way around it) and the warning FreeCAD shows when it starts."""

import http.client
import json
import os
import stat
import sys
import types
import unittest
import xmlrpc.client
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # the addon
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache / downloads BEFORE importing oscar
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from freecad.Oscar import bridge, commands  # noqa: E402
from freecad.Oscar.cad import server  # noqa: E402
from support import bridge_client  # noqa: E402
from PySide import QtWidgets  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
CALL = ("<?xml version='1.0'?><methodCall><methodName>execute_code</methodName>"
        "<params><param><value><string>x</string></value></param></params></methodCall>")


class Engine:
    def __init__(self):
        self.calls = []

    def execute_code(self, code):
        self.calls.append(code)
        return {"success": True}


class TokenTest(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()
        self.assertIn("listening", bridge_client.start(self.engine))
        self.addCleanup(server.stop)

    def status(self, *headers) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", server.port(), timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/")
        for key, value in (("Content-Type", "text/xml"), ("Content-Length", str(len(CALL))), *headers):
            conn.putheader(key, value)
        conn.endheaders(CALL.encode())
        return conn.getresponse().status

    def test_a_request_without_the_token_never_reaches_the_engine(self):
        self.assertEqual(self.status(), 401)
        self.assertEqual(self.status((server.TOKEN_HEADER, "")), 401)
        self.assertEqual(self.engine.calls, [])

    def test_a_wrong_token_is_refused(self):
        for wrong in ("x", bridge_client.token()[:-1], bridge_client.token() + "x", b"\xe9\xff"):   # the last: not ASCII
            with self.subTest(wrong=wrong):
                self.assertEqual(self.status((server.TOKEN_HEADER, wrong)), 401)
        self.assertEqual(self.engine.calls, [])

    def test_the_token_from_the_file_is_accepted(self):
        self.assertEqual(self.status((server.TOKEN_HEADER, bridge_client.token())), 200)
        self.assertTrue(bridge_client.proxy().execute_code("y")["success"])
        self.assertEqual(self.engine.calls, ["x", "y"])

    def test_the_old_no_token_switch_does_nothing(self):
        server.stop()
        with mock.patch.dict(os.environ, {"OSCAR_BRIDGE_REQUIRE_TOKEN": "0"}):
            bridge_client.start(self.engine)
            self.assertEqual(self.status(), 401)
        self.assertEqual(self.engine.calls, [])

    def test_a_server_that_somehow_has_no_token_refuses_everyone(self):
        with mock.patch.object(server._server, "bridge_token", ""):
            self.assertEqual(self.status((server.TOKEN_HEADER, "anything")), 401)
        self.assertEqual(self.engine.calls, [])

    def test_a_restart_rotates_the_token_and_a_stop_removes_the_file(self):
        old, path = bridge_client.token(), server.token_file()
        server.stop()
        self.assertFalse(os.path.exists(path))
        bridge_client.start(self.engine)
        self.assertNotEqual(bridge_client.token(), old)
        with self.assertRaises(xmlrpc.client.ProtocolError) as cm:
            bridge_client.proxy(with_token=old).execute_code("x")
        self.assertEqual(cm.exception.errcode, 401)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_only_the_user_can_read_the_token_file(self):
        self.assertEqual(stat.S_IMODE(os.stat(server.token_file()).st_mode), 0o600)

    def test_the_file_names_the_port(self):
        with open(server.token_file(), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["port"], server.port())


class DocumentTypeTest(unittest.TestCase):
    """XML entities need a document type declaration; no client sends one, so a body with one never reaches the parser."""
    BOMB = ("<!DOCTYPE x [<!ENTITY a 'aaaaaaaaaa'><!ENTITY b '&a;&a;&a;&a;'>]>" + CALL.partition("?>")[2].replace(
        "<string>x</string>", "<string>&b;</string>"))

    def setUp(self):
        self.engine = Engine()
        self.assertIn("listening", bridge_client.start(self.engine))
        self.addCleanup(server.stop)

    def post(self, body: bytes) -> bytes:
        conn = http.client.HTTPConnection("127.0.0.1", server.port(), timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/", body, {"Content-Type": "text/xml", server.TOKEN_HEADER: bridge_client.token()})
        return conn.getresponse().read()

    def test_a_document_type_is_refused_in_any_encoding(self):
        for encoding in ("utf-8", "utf-16"):
            with self.subTest(encoding=encoding):
                body = (f"<?xml version='1.0' encoding='{encoding}'?>" + self.BOMB).encode(encoding)
                with self.assertRaisesRegex(xmlrpc.client.Fault, "document type"):
                    xmlrpc.client.loads(self.post(body))
        self.assertEqual(self.engine.calls, [])

    def test_the_word_in_a_script_is_fine(self):
        self.assertTrue(bridge_client.proxy().execute_code("print('<!DOCTYPE html>')")["success"])
        self.assertEqual(self.engine.calls, ["print('<!DOCTYPE html>')"])

    def test_a_body_that_is_not_xml_gets_a_fault(self):
        with self.assertRaises(xmlrpc.client.Fault):
            xmlrpc.client.loads(self.post(b"not xml"))


class NoTokenFileTest(unittest.TestCase):
    def test_the_bridge_does_not_start_without_a_place_for_the_token(self):
        self.addCleanup(server.stop)
        self.assertIn("not started", server.start(Engine(), 0, token_file=""))
        self.assertFalse(server.is_running())

    def test_nor_when_the_file_cannot_be_written(self):
        self.addCleanup(server.stop)
        blocker = os.path.join(isolation.fresh_dir(), "file")
        open(blocker, "w").close()
        self.assertIn("not started", server.start(Engine(), 0, token_file=os.path.join(blocker, "token.json")))
        self.assertFalse(server.is_running())


class WarningTest(unittest.TestCase):
    """Starting the bridge warns inside FreeCAD, whichever way it starts."""

    def setUp(self):
        self.console = types.SimpleNamespace(PrintMessage=mock.Mock(), PrintWarning=mock.Mock(),
                                             PrintTranslatedUserWarning=mock.Mock())
        for patch in (mock.patch.object(bridge, "FreeCAD", types.SimpleNamespace(Console=self.console)),
                      mock.patch.object(bridge, "get_engine", Engine),
                      mock.patch.object(bridge, "configured_port", lambda: 0),
                      mock.patch.dict(os.environ, {bridge.ENV_TOKEN_FILE: os.path.join(isolation.fresh_dir(), "t.json")})):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(server.stop)

    def test_a_start_warns_in_the_report_view_and_as_a_notification(self):
        bridge.start(0)
        self.assertIn(bridge.WARNING, self.console.PrintWarning.call_args.args[0])
        self.assertIn(bridge.WARNING, self.console.PrintTranslatedUserWarning.call_args.args[1])
        self.assertIn("full permissions", bridge.WARNING)

    def test_a_failed_start_does_not_claim_the_bridge_is_on(self):
        with mock.patch.object(server, "start", return_value="bridge could not bind"):
            bridge.start(0)
        self.console.PrintWarning.assert_not_called()

    def toggle(self, answer: str) -> list:
        """Oscar → Toggle Oscar MCP bridge, with ``answer`` clicked in the warning; the boxes shown."""
        window = QtWidgets.QMainWindow()
        self.addCleanup(window.deleteLater)
        shown = []

        def click(box):
            shown.append((box.objectName(), box.text(), box.informativeText(), box.defaultButton().text()))
            next(b for b in box.buttons() if b.text() == answer).click()

        with mock.patch.object(commands, "Gui", types.SimpleNamespace(getMainWindow=lambda: window)), \
                mock.patch.object(QtWidgets.QMessageBox, "exec_", click):
            commands.BridgeToggleCommand().Activated()
        return shown

    def test_the_menu_command_asks_first_and_cancel_is_the_default(self):
        shown = self.toggle("Cancel")
        self.assertFalse(server.is_running())
        self.assertEqual(len(shown), 1)
        name, text, details, default = shown[0]
        self.assertEqual((name, default), ("oscarBridgeWarning", "Cancel"))
        self.assertIn("full permissions", text)
        self.assertEqual(details, bridge.WARNING)

    def test_the_menu_command_starts_after_a_yes_and_stops_without_asking(self):
        self.toggle("Start the bridge")
        self.assertTrue(server.is_running())
        self.assertEqual(self.toggle("Cancel"), [])
        self.assertFalse(server.is_running())


if __name__ == "__main__":
    unittest.main()
