# SPDX-License-Identifier: Apache-2.0
"""Approval for the files the AI model picks (``freecad.Oscar.fileguard``).

A tool that reads or writes a file at a path in its arguments shows the path to the user first and touches it only after a
yes. Nothing is asked for the chat's project folder, the files the user attached and the downloads they allowed. A property
that names a file (``Part::ImportStep.FileName`` reads one, ``Mesh::Export.FileName`` writes one) is a path like any other.

The gate's logic runs on plain Python (the dialog replaced by a stub); the tools need FreeCAD and are skipped without it.
The isolation header sets ``OSCAR_ALLOW_CODE=1`` for the whole suite, so every test here removes it first.
"""

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache / downloads BEFORE importing oscar (HOME is NOT touched)

from freecad.Oscar import codeguard, fileguard, netguard, turnlog  # noqa: E402
from freecad.Oscar.toolctx import ToolContext, use_context  # noqa: E402

_FREECAD_ERROR = ""
try:
    import FreeCAD as App  # noqa: E402
    import Part  # noqa: E402

    from freecad.Oscar import tools  # noqa: E402
except Exception as exc:   # pragma: no cover - plain interpreter without FreeCAD
    _FREECAD_ERROR = str(exc) or type(exc).__name__


class _GuardCase(unittest.TestCase):
    """No environment override; the dialog is a stub that records its calls and answers ``self.answer``."""

    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(codeguard.ENV_ALLOW, None)
        self.asked: list[dict] = []
        self.answer = "allow"
        self.events: list[tuple[str, dict]] = []
        for patcher in (mock.patch.object(netguard, "ask_user", side_effect=self._ask),
                        mock.patch.object(turnlog, "log_event", lambda _event, /, **fields: self.events.append((_event, fields))),
                        mock.patch.dict(fileguard._CHAT_FILES, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = os.path.realpath(folder.name)
        self.project = types.SimpleNamespace(root=os.path.join(self.tmp, "project"))
        os.makedirs(self.project.root)
        self.state: dict = {}

    def _ask(self, title, text, **kw):
        self.asked.append({"title": title, "text": text, **kw})
        return self.answer

    def file(self, name="secret.step", folder=""):
        path = os.path.join(folder or self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x")
        return path

    def context(self, chat="chat-1", state=None):
        return use_context(ToolContext(state=self.state if state is None else state, conversation_id=chat,
                                       project=self.project))

    def gate(self, path, mode=fileguard.READ, tool="import_file", **kw):
        with self.context(**kw):
            return fileguard.gate(path, mode, tool)


class GateTest(_GuardCase):
    def test_a_path_the_model_picked_is_shown_and_asked_about(self):
        path = self.file()
        self.assertEqual(self.gate(path), "")
        (asked,) = self.asked
        self.assertIn(path, asked["text"])
        self.assertIn("goes to the AI model", asked["informative"])
        self.assertEqual((asked["default"], asked["op"], asked["object_name"]),
                         ("deny", "file_permission", "oscarFileApproval"))
        self.assertEqual([c.key for c in asked["choices"]], ["allow", "deny"])

    def test_a_no_or_no_answer_refuses_and_is_not_asked_again_this_turn(self):
        for answer in ("deny", netguard.NO_ANSWER, netguard.FAILED):
            with self.subTest(answer=answer):
                self.asked.clear()
                self.answer, state, path = answer, {}, self.file(f"{answer or 'none'}.step")
                first = self.gate(path, state=state)
                self.assertIn("nothing was done", first)
                self.assertIn("attach the file", first)
                self.answer = "allow"
                self.assertEqual(self.gate(path, state=state), first)
                self.assertEqual(len(self.asked), 1)
                self.assertEqual(self.gate(path, state={}), "")          # the next turn may ask again
                self.assertEqual(len(self.asked), 2)

    def test_a_yes_is_for_one_path_one_kind_of_use_and_one_turn(self):
        path = self.file()
        self.gate(path)
        self.gate(path)
        self.assertEqual(len(self.asked), 1)
        self.gate(self.file("other.step"))
        self.assertEqual(len(self.asked), 2)
        self.gate(path, fileguard.SAVE, "save_document")                # reading it is no permission to replace it
        self.assertEqual(len(self.asked), 3)
        self.gate(path, state={})
        self.assertEqual(len(self.asked), 4)

    def test_the_project_folder_needs_no_question_and_its_neighbour_does(self):
        self.assertEqual(self.gate(os.path.join(self.project.root, "exports", "a.step")), "")
        self.assertEqual(self.gate(self.project.root, fileguard.EXPORT, "export_model"), "")
        self.assertEqual(self.asked, [])
        self.gate(self.project.root + "-other/a.step")
        self.gate(os.path.join(self.project.root, "..", "a.step"))
        self.assertEqual(len(self.asked), 2)

    @unittest.skipIf(sys.platform == "win32", "symlinks need a privilege on Windows")
    def test_a_link_is_asked_about_as_the_file_it_points_to(self):
        target, link = self.file(), os.path.join(self.project.root, "part.step")
        os.symlink(target, link)
        self.gate(link)
        self.assertIn(target, self.asked[0]["text"])
        self.assertNotIn(link, self.asked[0]["text"])

    def test_what_the_user_attached_needs_no_question_in_that_chat(self):
        path = self.file()
        fileguard.remember([path], conversation_id="chat-1", state=self.state)
        self.assertEqual(self.gate(path), "")
        self.assertEqual(self.gate(path, state={}), "")                 # a later turn of the chat
        self.assertEqual(self.asked, [])
        self.gate(path, chat="chat-2", state={})
        self.assertEqual(len(self.asked), 1)

    def test_an_allowed_download_needs_no_second_question(self):
        path = self.file()
        with self.context():
            fileguard.remember_download(path)
        self.assertEqual(self.gate(path), "")
        self.assertEqual(self.asked, [])

    def test_a_chat_without_an_id_remembers_for_the_turn_only(self):
        path = self.file()
        fileguard.remember([path], state=self.state)
        self.assertEqual(self.gate(path, chat=""), "")
        self.assertEqual(fileguard._CHAT_FILES, {})
        self.gate(path, chat="", state={})
        self.assertEqual(len(self.asked), 1)

    def test_replacing_a_file_is_said(self):
        self.gate(self.file("model.FCStd"), fileguard.SAVE, "save_document")
        self.gate(os.path.join(self.tmp, "new.FCStd"), fileguard.SAVE, "save_document")
        self.assertIn("replaces the file", self.asked[0]["informative"])
        self.assertEqual(self.asked[1]["informative"], "")

    def test_nobody_to_ask_is_a_no(self):
        self.answer = netguard.NO_HUMAN
        self.assertIn("nobody can be asked", self.gate(self.file()))

    def test_unattended_sessions_and_replayed_steps_are_not_asked(self):
        path = self.file()
        with fileguard.recorded_steps():
            self.assertEqual(self.gate(path), "")
        os.environ[codeguard.ENV_ALLOW] = "1"
        self.assertEqual(self.gate(path), "")
        self.assertEqual(self.asked, [])
        with mock.patch.object(codeguard, "_has_window", return_value=True):     # with a window there is somebody to ask
            self.gate(path)
        self.assertEqual(len(self.asked), 1)

    def test_the_log_never_names_the_file(self):
        self.gate(self.file())
        self.assertEqual([name for name, _fields in self.events], ["file_permission"])
        self.assertNotIn("secret", repr(self.events))


@unittest.skipIf(_FREECAD_ERROR, f"needs FreeCAD ({_FREECAD_ERROR})")
class ToolsTest(_GuardCase):
    """The real tools on a real document: what a no leaves behind, and what a yes does."""

    def setUp(self):
        super().setUp()
        self.doc = App.newDocument("Guarded")
        self.addCleanup(lambda: App.closeDocument(self.doc.Name))
        self.step = os.path.join(self.tmp, "part.step")
        Part.makeBox(10, 20, 30).exportStep(self.step)

    def run_tool(self, name, **args):
        with self.context():
            text, _image, is_error = tools.run_tool(name, args)
        return text, is_error

    def names(self):
        return [o.Name for o in self.doc.Objects]

    def both_answers(self, call, done):
        """``call`` changes nothing after a no; after a yes in the next turn it works."""
        self.answer = "deny"
        text, is_error = call()
        self.assertTrue(is_error, text)
        self.assertIn("declined", text)
        self.assertFalse(done())
        self.assertEqual(len(self.asked), 1)
        self.state, self.answer = {}, "allow"
        text, is_error = call()
        self.assertFalse(is_error, text)
        self.assertTrue(done())
        self.assertEqual(len(self.asked), 2)

    def test_import_file(self):
        self.both_answers(lambda: self.run_tool("import_file", path=self.step, doc_name=self.doc.Name,
                                                include_screenshot=False), lambda: bool(self.names()))

    def test_import_file_of_an_attachment_asks_nothing(self):
        fileguard.remember([self.step], conversation_id="chat-1")
        text, is_error = self.run_tool("import_file", path=self.step, doc_name=self.doc.Name, include_screenshot=False)
        self.assertFalse(is_error, text)
        self.assertEqual(self.asked, [])

    def test_a_missing_file_is_said_without_a_question(self):
        text, is_error = self.run_tool("import_file", path=os.path.join(self.tmp, "none.step"), include_screenshot=False)
        self.assertTrue(is_error)
        self.assertIn("file not found", text)
        self.assertEqual(self.asked, [])

    def test_import_reference_part(self):
        self.answer = "deny"
        text, is_error = self.run_tool("import_reference_part", doc_name=self.doc.Name, path=self.step)
        self.assertTrue(is_error, text)
        self.assertIn("declined", text)
        self.assertEqual(self.names(), [])

    def test_save_document(self):
        target = os.path.join(self.tmp, "copy.FCStd")
        self.both_answers(lambda: self.run_tool("save_document", doc_name=self.doc.Name, path=target),
                          lambda: os.path.exists(target))

    def test_export_model(self):
        self.doc.addObject("Part::Box", "Box")
        self.doc.recompute()
        folder = os.path.join(self.tmp, "out")
        self.answer = "deny"
        text, is_error = self.run_tool("export_model", doc_name=self.doc.Name, directory=folder, formats=["step"])
        self.assertTrue(is_error, text)
        self.assertFalse(os.path.exists(folder))

    def test_a_new_object_that_reads_a_file(self):
        self.both_answers(lambda: self.run_tool("create_object", doc_name=self.doc.Name, obj_type="Part::ImportStep",
                                                obj_name="Reader", obj_properties={"FileName": self.step},
                                                include_screenshot=False), lambda: bool(self.names()))
        self.assertIn("Reader.FileName", self.asked[0]["text"])

    def test_an_edit_that_makes_an_object_write_a_file(self):
        import Mesh

        source = self.doc.addObject("Mesh::Feature", "Source")
        source.Mesh = Mesh.createBox(1, 1, 1)
        writer = self.doc.addObject("Mesh::Export", "Writer")
        writer.Source = source
        self.doc.recompute()
        target = os.path.join(self.tmp, "out.stl")
        self.both_answers(lambda: self.run_tool("edit_object", doc_name=self.doc.Name, obj_name="Writer",
                                                obj_properties={"FileName": target}, include_screenshot=False),
                          lambda: os.path.exists(target))

    def test_an_expression_cannot_name_a_file(self):
        self.doc.addObject("Part::ImportStep", "Reader")
        self.doc.addObject("Spreadsheet::Sheet", "Params")
        self.doc.recompute()
        text, is_error = self.run_tool("bind_expression", doc_name=self.doc.Name, object="Reader", property="FileName",
                                       expression=f"<<{self.step}>>")
        self.assertTrue(is_error)
        self.assertIn("names a file", text)
        self.assertEqual(self.doc.Reader.FileName, "")
        self.assertEqual(self.asked, [])

    def test_ordinary_properties_ask_nothing(self):
        text, is_error = self.run_tool("create_object", doc_name=self.doc.Name, obj_type="Part::Box", obj_name="Box",
                                       obj_properties={"Length": 5, "Label": "/etc/passwd"}, include_screenshot=False)
        self.assertFalse(is_error, text)
        self.assertEqual(self.asked, [])

    def test_no_tool_takes_a_path_the_gate_does_not_know(self):
        """A new tool with a path argument fails here: gate it (``fileguard.gate``), then add it to the list."""
        gated = {("import_file", "path"), ("import_reference_part", "path"), ("save_document", "path"),
                 ("export_model", "directory")}
        bound = {("download_file", "filename"), ("insert_part_from_library", "relative_path")}   # stay in their own folder

        def arguments(schema):
            for name, value in (schema.get("properties") or {}).items():
                yield name
                yield from arguments(value)
                if isinstance(value.get("items"), dict):
                    yield from arguments(value["items"])

        found = {(spec.name, name) for spec in tools.specs() for name in arguments(spec.parameters)
                 if any(word in name.lower() for word in ("path", "file", "dir", "folder"))}
        self.assertEqual(found, gated | bound)

    def test_every_type_that_names_a_file_is_recognised(self):
        """By FreeCAD's own list of types, so a type a later FreeCAD adds is looked at too."""
        from freecad.Oscar.cad.properties import is_file_property

        seen = set()
        for type_id in ("Part::ImportStep", "Part::ImportBrep", "Part::ImportIges", "Mesh::Import", "Mesh::Export",
                        "Part::CurveNet", "Image::ImagePlane", "TechDraw::DrawSVGTemplate", "TechDraw::DrawViewImage",
                        "App::VRMLObject", "App::InventorObject", "App::DocumentObjectFileIncluded"):
            try:
                obj = self.doc.addObject(type_id, "Probe")
            except Exception:  # noqa: BLE001 - its module is not loaded here
                continue
            found = [p for p in obj.PropertiesList if is_file_property(obj, p)]
            self.assertTrue(found, type_id)
            seen.add(type_id)
        self.assertLessEqual({"Part::ImportStep", "Mesh::Export"}, seen)


if __name__ == "__main__":
    unittest.main()
