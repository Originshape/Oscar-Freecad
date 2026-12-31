# SPDX-License-Identifier: Apache-2.0
"""Nothing goes to a remote AI service before the user allowed it in FreeCAD (``data_consent``, ``data_consent_gui``):
which services need a yes and for which data, that no request is made without it (chat, Test connection, model lists,
sign-in, account, settings sync, workspace, update check), what the question says, where it is asked, and taking a yes
back. The OriginShape server is the fake one, treated as if it were remote.
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache / downloads BEFORE importing oscar (HOME is NOT touched)

try:
    from PySide import QtWidgets  # noqa: E402

    from freecad.Oscar import (connect, connect_gui, data_consent, data_consent_gui, params, profile_gate,  # noqa: E402
                               provider_check, provider_probe, providers, settings_sync, settings_ui, updates)
    from freecad.Oscar.auth import session, transport  # noqa: E402
    from freecad.Oscar.data_consent import (ACCOUNT_KINDS, KINDS, PROVIDER_KINDS, SHARED_CHATS, UPDATE_KINDS,  # noqa: E402
                                            WORKSPACE_KINDS, Service)
    from freecad.Oscar.params import Profile  # noqa: E402
    from test_account_panel import RecordingWorker, _own, _PanelCase  # noqa: E402
    from test_account_ui import _DialogCase  # noqa: E402
    _IMPORT_ERROR = None
except ImportError as e:  # FreeCAD / PySide missing: the whole module skips
    _IMPORT_ERROR = e
    _PanelCase = _DialogCase = unittest.TestCase


_app = None


def setUpModule():
    global _app
    if _IMPORT_ERROR is not None:
        raise unittest.SkipTest(f"Qt / FreeCAD unavailable: {_IMPORT_ERROR}")
    _app = QtWidgets.QApplication.instance()
    if _app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # never open a window on the user's screen
        _app = QtWidgets.QApplication(sys.argv[:1])


def _profile(url="https://api.openai.com/v1", provider="openai_compat", model="m", **over):
    return Profile(name="P", provider=provider, base_url=url, model=model, api_key="k", **over)


class _Asking:
    """Consent as in FreeCAD, starting from none; ``answer`` is what the user clicks, ``asked`` the services asked about."""

    def start_asking(self, answer=False):
        self.answer, self.asked = answer, []
        asking = isolation.asking_for_consent()
        asking.__enter__()
        self.addCleanup(asking.__exit__, None, None, None)

        def click(dialog):
            self.asked.append(dialog)
            return QtWidgets.QDialog.Accepted if self.answer else QtWidgets.QDialog.Rejected

        for patcher in (mock.patch.object(data_consent_gui.DataConsentDialog, "exec_", click),
                        mock.patch.object(data_consent, "_on_this_computer", lambda _url: False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def questions(self) -> list[str]:
        return [d.windowTitle() + " " + " ".join(label.text() for label in d.findChildren(QtWidgets.QLabel))
                for d in self.asked]


class ServiceTest(unittest.TestCase):
    def test_the_service_is_named_and_kept_by_its_address(self):
        openai = data_consent.service_for(_profile())
        self.assertEqual((openai.key, openai.name, openai.kinds),
                         ("https://api.openai.com", "OpenAI (api.openai.com)", PROVIDER_KINDS))
        self.assertEqual(data_consent.service_for(_profile("https://API.openai.com:443/v2/x")).key, openai.key)
        self.assertEqual(data_consent.service_for(_profile("https://llm.example.com:8443/v1")).name, "llm.example.com:8443")
        self.assertNotEqual(data_consent.service_for(_profile("http://api.openai.com/v1")).key, openai.key)
        anthropic = data_consent.service_for(_profile("", provider="anthropic"))
        self.assertEqual(anthropic.key, "https://api.anthropic.com")
        self.assertIn("api.anthropic.com", anthropic.name)

    def test_only_a_service_on_this_computer_needs_no_answer(self):
        for url in ("http://localhost:11434/v1", "http://127.0.0.1:1234/v1", "http://127.8.8.8/v1", "http://[::1]:8080/v1"):
            self.assertIsNone(data_consent.service_for(_profile(url)), url)
        for url in ("http://192.168.1.20:11434/v1", "http://0.0.0.0:11434/v1", "http://[fe80::1]:8080/v1",
                    "http://localhost.example.com/v1", "http://127.0.0.1.example.com/v1", "http://127.0.0.1@example.com/v1"):
            self.assertIsNotNone(data_consent.service_for(_profile(url)), url)
        self.assertIsNone(data_consent.service_for(_profile("")))          # not usable: nothing to ask about

    def test_a_cloud_model_of_the_local_ollama_is_a_remote_service(self):
        local = "http://localhost:11434/v1"
        for model in ("gpt-oss:120b-cloud", "kimi-k2:cloud"):
            self.assertEqual(data_consent.service_for(_profile(local, model=model)).key, "https://ollama.com", model)
        for model in ("qwen2.5:7b", "cloud", "my-cloud"):
            self.assertIsNone(data_consent.service_for(_profile(local, model=model)), model)

    def test_originshape_is_the_configured_server(self):
        with mock.patch.dict(os.environ, {"OSCAR_API_URL": "https://app.originshape.design"}):
            service = data_consent.service_for(params.account_profile())
            self.assertEqual((service.key, service.kinds, service.account),
                             ("https://app.originshape.design", ACCOUNT_KINDS, True))
        with mock.patch.dict(os.environ, {"OSCAR_API_URL": "http://127.0.0.1:3000"}):
            self.assertIsNone(data_consent.account_service())

    def test_every_kind_is_described(self):
        self.assertLessEqual({*PROVIDER_KINDS, *WORKSPACE_KINDS, *UPDATE_KINDS}, set(KINDS))
        self.assertLessEqual(set(UPDATE_KINDS), set(ACCOUNT_KINDS))
        self.assertLessEqual(set(ACCOUNT_KINDS), set(WORKSPACE_KINDS))


class AnswerTest(_Asking, unittest.TestCase):
    def setUp(self):
        self.addCleanup(params.restore_state, params.backup_state())
        self.start_asking()
        self.service = Service("https://api.example.com", "api.example.com", PROVIDER_KINDS)

    def test_a_yes_is_for_one_service_and_the_kinds_it_named(self):
        self.assertFalse(data_consent.allowed(self.service))
        data_consent.allow(self.service)
        self.assertTrue(data_consent.allowed(self.service))
        self.assertFalse(data_consent.allowed(Service("https://api.other.com", "x", PROVIDER_KINDS)))
        more = Service(self.service.key, self.service.name, (*PROVIDER_KINDS, "ratings"))
        self.assertEqual(data_consent.missing(more), ("ratings",))
        self.assertFalse(data_consent.allowed(more))

    def test_a_smaller_yes_later_does_not_shrink_an_earlier_one(self):
        data_consent.allow(self.service)
        data_consent.allow(Service(self.service.key, self.service.name, ("version",)))
        self.assertTrue(data_consent.allowed(self.service))

    def test_a_no_to_sharing_the_chats_is_a_yes_to_the_rest(self):
        service = data_consent.account_service()
        self.assertFalse(data_consent.shares_chats())            # no answer is no
        data_consent.allow(service, (SHARED_CHATS,))
        self.assertTrue(data_consent.allowed(service))
        self.assertFalse(data_consent.shares_chats())
        data_consent.require_account()                           # requests to the account go through
        self.assertIn("without a copy of your chats", data_consent.granted()[0]["label"])
        data_consent.allow(data_consent.account_service(UPDATE_KINDS))      # another yes keeps the no
        self.assertFalse(data_consent.shares_chats())
        self.assertEqual(data_consent.missing(service), ())
        data_consent.share_chats(True)                           # changed in the settings, both ways
        self.assertTrue(data_consent.shares_chats())
        data_consent.share_chats(False)
        self.assertFalse(data_consent.shares_chats())
        self.assertTrue(data_consent.allowed(service))

    def test_only_an_optional_kind_can_be_declined(self):
        service = data_consent.account_service()
        data_consent.allow(service, ("messages", SHARED_CHATS))
        self.assertIn("messages", params.get_data_consents()[service.key]["kinds"])
        state = {"data_consents": {service.key: {"kinds": [k for k in ACCOUNT_KINDS if k != "messages"],
                                                 "declined": ["messages"]}}}
        with mock.patch.object(params, "_read_state", return_value=state):
            self.assertEqual(data_consent.missing(service), ("messages",))

    def test_a_yes_from_before_the_choice_does_not_share_the_chats(self):
        service = data_consent.account_service()
        before = (*(k for k in ACCOUNT_KINDS if k != SHARED_CHATS), "records")
        params.add_data_consent(service.key, service.name, before)
        self.assertFalse(data_consent.shares_chats())
        self.assertEqual(data_consent.missing(service), (SHARED_CHATS,))         # asked again, about this only

    def test_a_yes_from_the_box_that_started_ticked_does_not_count_and_a_no_does(self):
        service = data_consent.account_service()
        rest = tuple(k for k in ACCOUNT_KINDS if k != SHARED_CHATS)
        params.add_data_consent(service.key, service.name, (*rest, "chat_copies"))      # as 0.3.0 stored Allow
        self.assertFalse(data_consent.shares_chats())
        self.assertEqual(data_consent.missing(service), (SHARED_CHATS,))                # asked again, about this only
        self.assertFalse(data_consent.box_starts_ticked(service, SHARED_CHATS))
        params.add_data_consent(service.key, service.name, rest, ("chat_copies",))      # the box was unticked by hand
        self.assertEqual(data_consent.missing(service), ())                             # respected: not asked again
        self.assertFalse(data_consent.shares_chats())
        data_consent.share_chats(True)
        self.assertTrue(data_consent.shares_chats())

    def test_taking_it_back(self):
        data_consent.allow(self.service)
        self.assertEqual([row["key"] for row in data_consent.granted()], [self.service.key])
        self.assertTrue(data_consent.withdraw(self.service.key))
        self.assertFalse(data_consent.allowed(self.service))
        self.assertEqual(data_consent.granted(), [])
        self.assertFalse(data_consent.withdraw(self.service.key))

    def test_an_answer_that_cannot_be_read_is_a_no(self):
        data_consent.allow(self.service)
        with mock.patch.object(params, "_read_file_state", side_effect=PermissionError(13, "busy")):
            self.assertFalse(data_consent.allowed(self.service))
        for damaged in ([], "yes", {self.service.key: True}, {self.service.key: {"kinds": "all"}},
                        {self.service.key: {"kinds": [1, None]}}):
            with mock.patch.object(params, "_read_state", return_value={"data_consents": damaged}):
                self.assertFalse(data_consent.allowed(self.service), damaged)

    def test_saving_the_profiles_keeps_the_answers(self):
        data_consent.allow(self.service)
        params.save_profiles([_profile()])
        self.assertTrue(data_consent.allowed(self.service))


class NothingIsSentTest(_Asking, unittest.TestCase):
    """Without a yes no request leaves, whoever makes it."""

    def setUp(self):
        self.addCleanup(params.restore_state, params.backup_state())
        self.start_asking()
        import requests

        self.sent = []
        for name in ("get", "post", "request"):
            patcher = mock.patch.object(requests, name, lambda *a, _n=name, **k: self.sent.append((_n, a)) or self.fail(a))
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_to_your_own_provider(self):
        for profile in (_profile(), _profile("", provider="anthropic", model="claude-sonnet-4-5"),
                        _profile("https://openrouter.ai/api/v1"), _profile("http://192.168.1.20:11434/v1")):
            self.assertEqual(profile_gate.refusal(profile)[0], "data_consent")
            with self.assertRaises(providers.ProviderError) as caught:
                providers.make_provider(profile)
            self.assertIn("until you allow it", str(caught.exception))
            models, error = provider_probe.list_models(profile)
            self.assertEqual(models, [])
            self.assertIn("until you allow it", error)
            self.assertEqual(provider_probe.probe(profile), {})
            self.assertFalse(provider_check.run_connection_test(profile).ok)
        self.assertEqual(self.sent, [])

    def test_by_the_websites_test(self):
        params.save_profiles([_profile()])
        passed, message, _checks = settings_sync.run_profile_test(params.load_profiles()[0].id)
        self.assertFalse(passed)
        self.assertIn("until you allow it", message)
        self.assertEqual(self.sent, [])

    def test_to_originshape(self):
        url = "https://app.example.test"
        with self.assertRaises(transport.NotAllowed):
            transport.request("GET", url + "/v1/me")
        with self.assertRaises(transport.NotAllowed):
            transport.download(url + "/v1/connect/attachments/1", os.path.join(isolation.fresh_dir(), "f"), max_bytes=9)
        with self.assertRaises(transport.NotAllowed):
            updates.fetch(url)
        with self.assertRaises(providers.ProviderError):
            providers.make_provider(params.account_profile())
        self.assertEqual(self.sent, [])

    def test_the_yes_must_be_for_the_server_the_request_goes_to(self):
        data_consent.allow(data_consent.account_service(url="https://app.example.test"))
        with self.assertRaises(transport.NotAllowed):
            transport.request("GET", "https://other.example.test/v1/me")
        self.assertEqual(self.sent, [])

    def test_a_yes_to_the_update_check_is_not_one_to_the_rest(self):
        url = "https://app.example.test"
        data_consent.allow(data_consent.account_service(UPDATE_KINDS, url))
        with self.assertRaises(transport.NotAllowed):
            transport.request("GET", url + "/v1/me")
        reply = transport.Reply(200, {}, b'{"latest_version": "9.0.0", "min_version": "0.1.0", "download_url": ""}')
        with mock.patch.object(transport.requests, "request", side_effect=ConnectionError("made")) as made:
            with self.assertRaises(transport.AuthUnavailable):
                updates.fetch(url)
        self.assertEqual(made.call_count, 1)
        self.assertEqual(updates.parse(reply.json()).latest_version, "9.0.0")

    def test_signing_out_still_tells_the_server(self):
        with mock.patch.object(transport.requests, "request", side_effect=ConnectionError("made")) as made:
            self.assertFalse(transport.revoke_quietly("https://app.example.test/oauth/revoke", "refresh-token-1"))
        self.assertEqual(made.call_count, 1)

    def test_no_daily_check(self):
        with mock.patch.dict(os.environ, {updates.ENV: ""}):
            self.assertTrue(updates.wanted())
            self.assertFalse(updates.enabled())
            data_consent.allow(data_consent.account_service(UPDATE_KINDS))
            self.assertTrue(updates.enabled())


class QuestionTest(_Asking, unittest.TestCase):
    def setUp(self):
        self.addCleanup(params.restore_state, params.backup_state())
        self.start_asking()

    def dialog(self, service):
        dialog = data_consent_gui.DataConsentDialog(service)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_it_names_the_service_and_every_kind_of_data(self):
        for service in (data_consent.service_for(_profile()), data_consent.account_service(),
                        data_consent.account_service(WORKSPACE_KINDS), data_consent.account_service(UPDATE_KINDS)):
            dialog = self.dialog(service)
            text = " ".join(label.text() for label in dialog.findChildren(QtWidgets.QLabel))
            self.assertIn(service.name, text)
            for kind in service.kinds:
                self.assertIn(KINDS[kind], text)
            self.assertNotIn("new: ", text)
            self.assertIn("take this back", text)

    def share_box(self, dialog):
        return dialog.findChild(QtWidgets.QCheckBox, f"oscarDataConsent_{SHARED_CHATS}")

    def test_the_question_about_originshape_has_a_box_for_the_chats(self):
        self.assertIsNone(self.share_box(self.dialog(data_consent.service_for(_profile()))))
        self.assertIsNone(self.share_box(self.dialog(data_consent.account_service(UPDATE_KINDS))))
        box = self.share_box(self.dialog(data_consent.account_service()))
        self.assertFalse(box.isChecked())                        # sharing is the user's own act
        with mock.patch.object(data_consent_gui.DataConsentDialog, "exec_", lambda _dialog: QtWidgets.QDialog.Accepted):
            self.assertTrue(data_consent_gui.ask_account(None))  # Allow, without touching the box
        self.assertFalse(data_consent.shares_chats())
        data_consent.withdraw(data_consent.account_service().key)

        def tick_and_refuse(dialog):
            self.share_box(dialog).setChecked(True)
            return QtWidgets.QDialog.Rejected

        with mock.patch.object(data_consent_gui.DataConsentDialog, "exec_", tick_and_refuse):
            self.assertFalse(data_consent_gui.ask_account(None))   # Don't allow, with the box ticked: nothing is shared
        self.assertFalse(data_consent.shares_chats())

    def test_the_box_decides_and_a_no_is_remembered(self):
        for ticked in (False, True):
            with self.subTest(ticked=ticked):
                data_consent.withdraw(data_consent.account_service().key)

                def click(dialog, ticked=ticked):
                    self.share_box(dialog).setChecked(ticked)
                    return QtWidgets.QDialog.Accepted

                with mock.patch.object(data_consent_gui.DataConsentDialog, "exec_", click):
                    self.assertTrue(data_consent_gui.ask_account(None))
                self.assertEqual(data_consent.shares_chats(), ticked)
                # Asked again later, about something else: the box is as the user left it.
                self.assertEqual(self.share_box(self.dialog(data_consent.account_service(WORKSPACE_KINDS))).isChecked(), ticked)

    def test_the_answer_is_no_unless_the_user_clicks_allow(self):
        dialog = self.dialog(data_consent.service_for(_profile()))
        self.assertTrue(dialog.deny_btn.isDefault())
        self.assertFalse(dialog.allow_btn.isDefault() or dialog.allow_btn.autoDefault())
        dialog.reject()                                     # Esc, the close button
        self.assertEqual(dialog.result(), QtWidgets.QDialog.Rejected)
        self.dialog(data_consent.service_for(_profile())).deny_btn.click()
        dialog = self.dialog(data_consent.service_for(_profile()))
        dialog.allow_btn.click()
        self.assertEqual(dialog.result(), QtWidgets.QDialog.Accepted)

    def test_a_yes_is_asked_for_once_and_a_no_every_time(self):
        for _ in range(2):
            self.assertFalse(data_consent_gui.ask_profile(None, _profile()))
        self.assertEqual(len(self.asked), 2)
        self.answer = True
        for _ in range(2):
            self.assertTrue(data_consent_gui.ask_profile(None, _profile()))
        self.assertEqual(len(self.asked), 3)

    def test_a_new_kind_is_asked_about_and_marked(self):
        service = data_consent.service_for(_profile())
        data_consent.allow(Service(service.key, service.name, tuple(k for k in service.kinds if k != "paths")))
        self.assertFalse(data_consent_gui.ask(None, service))
        (question,) = self.questions()
        self.assertIn("new: " + KINDS["paths"], question)
        self.assertEqual(question.count("new: "), 1)

    def test_a_yes_that_cannot_be_saved_counts_as_a_no(self):
        self.answer = True
        with mock.patch.object(params, "add_data_consent", side_effect=PermissionError(13, "busy")), \
                mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
            self.assertFalse(data_consent_gui.ask_profile(None, _profile()))
        self.assertIn("nothing is sent", warning.call_args[0][2])

    def test_a_computer_connected_to_the_workspace_is_asked_about_it_too(self):
        params.set_bool(connect.PREF, True)
        self.answer = True
        self.assertTrue(data_consent_gui.ask_account(None))
        self.assertIn(KINDS["workspace"], self.questions()[0])
        self.assertTrue(data_consent.allowed(data_consent.account_service(WORKSPACE_KINDS)))
        self.assertEqual(len(self.asked), 1)


class PanelTest(_Asking, _PanelCase):
    def test_the_first_message_to_a_provider_asks_and_a_no_sends_nothing(self):
        self.use([_own()])
        self.start_asking(answer=False)
        p = self.panel()
        p.input.setPlainText("build a flange")
        p._send()
        self.assertEqual(len(self.asked), 1)
        self.assertIn("llm.example.test", self.questions()[0])
        self.assertEqual(RecordingWorker.instances, [])
        self.assertEqual(p.input.toPlainText(), "build a flange")
        self.assertIn("Not sent. Oscar sends nothing to llm.example.test", p.blocks[-1].text)
        self.answer = True
        p._send()
        self.assertEqual(len(RecordingWorker.instances), 1)
        self.assertEqual(p.input.toPlainText(), "")
        self.assertEqual(len(self.asked), 2)

    def test_after_a_yes_the_next_messages_are_not_asked_about(self):
        self.use([_own()])
        self.start_asking(answer=True)
        p = self.panel()
        for _ in range(2):
            p.input.setPlainText("build a flange")
            p._send()
            p.worker = None
        self.assertEqual(len(RecordingWorker.instances), 2)
        self.assertEqual(len(self.asked), 1)

    def test_a_missing_key_is_said_before_anything_is_asked(self):
        self.use([_own(provider="anthropic", base_url="", api_key="")])
        self.start_asking()
        self.assertEqual(self.panel()._send_blocker(params.active_profile()), "no_key")

    def test_opening_a_menu_neither_asks_nor_sends(self):
        self.use([_own()])
        self.start_asking()
        p = self.panel()
        with mock.patch.object(providers, "list_models", side_effect=AssertionError("asked for models")):
            p._rebuild_profile_menu()
            p._rebuild_model_menu()
        self.assertEqual(p._catalog_jobs, {})
        self.assertEqual(self.asked, [])
        self.assertIn("Mine — asks before sending", [a.text() for a in p.profile_menu.actions()])
        data_consent.allow(data_consent.service_for(_own()))        # in the settings, meanwhile
        with mock.patch.object(providers, "list_models", return_value=(["m1", "m2"], "")):
            p._rebuild_profile_menu()
            self.assertTrue(self.wait(lambda: p._model_catalogs["Mine"].get("models")))
            p._rebuild_profile_menu()
        self.assertIn("Mine — 2 models", [a.text() for a in p.profile_menu.actions()])

    def test_a_signed_out_account_is_offered_the_sign_in_first(self):
        self.start_asking()
        p = self.panel()
        p.input.setPlainText("build a flange")
        p._send()
        self.assertEqual(self.asked, [])
        self.assertEqual(self.onboarding(p)[-1].reason, "signed_out")
        self.assertEqual(self.fake.calls, [])

    def test_an_account_signed_in_before_the_update_is_asked_at_the_first_message(self):
        self.sign_in()
        del self.fake.calls[:]
        self.start_asking(answer=False)
        p = self.panel()
        self.assertTrue(self.wait(lambda: p._account_state().get("error_code") == "not_allowed"))
        self.assertTrue(p._account_state()["signed_in"])
        p.input.setPlainText("build a flange")
        p._send()
        self.assertEqual((len(self.asked), RecordingWorker.instances, self.fake.calls), (1, [], []))
        self.answer = True
        p._send()
        self.assertEqual(len(RecordingWorker.instances), 1)
        self.assertTrue(self.wait(lambda: p.account_btn.text() == "42.5 credits"), p.account_btn.text())

    def test_a_task_from_the_workspace_never_opens_the_question(self):
        self.sign_in()
        self.start_asking(answer=True)
        p = self.panel()
        turn = mock.Mock()
        p._send(workspace=SimpleNamespace(text="build", attachments=[], profile=params.account_profile(), turn=turn))
        self.assertEqual(self.asked, [])
        turn.refuse.assert_called_once_with("data_consent")
        self.assertIn("data_consent", connect_gui.BLOCKER_TEXT)
        self.assertEqual(RecordingWorker.instances, [])


class SettingsTest(_Asking, _DialogCase):
    def own_dialog(self):
        return self.dialog([_own()])

    def test_models_and_test_ask_first(self):
        self.start_asking(answer=False)
        d = self.own_dialog()
        d._load_models()
        self.assertIn("Nothing was sent", d.test_label.text())
        d._test()
        self.assertIn("Nothing was sent", d.test_label.text())
        self.assertEqual((len(self.asked), d._jobs), (2, {}))
        self.answer = True
        with mock.patch.object(providers, "list_models", return_value=(["m1"], "")) as listed:
            d._load_models()
            self.assertTrue(self.wait(lambda: listed.called and not d._job_running("models")))
        self.assertEqual(d.consent_list.count(), 1)

    def test_every_sign_in_asks_first(self):
        self.start_asking(answer=False)
        d = self.dialog()
        d.account_key_edit.setText("os_live_" + "a" * 24)
        for start in (d._account_sign_in, d._account_sign_in_code, d._account_use_key):
            start()
            self.assertIn("until you allow it", d.account_status.text())
        self.assertEqual((len(self.asked), self.fake.calls, self.opened, d._jobs), (3, [], [], {}))
        self.assertIn(KINDS["signin"], self.questions()[0])

    def test_a_yes_goes_on_with_the_sign_in(self):
        self.start_asking(answer=True)
        d = self.dialog()
        d._account_sign_in()
        self.assertEqual(len(self.opened), 1)
        self.play_browser()
        self.assertTrue(self.wait(lambda: "Signed in" in d.account_status.text()), d.account_status.text())
        self.assertEqual(len(self.asked), 1)

    def test_connecting_the_workspace_asks_about_it(self):
        self.start_asking(answer=False)
        d = self.dialog()
        d.connect_check.setChecked(True)
        self.assertFalse(d.connect_check.isChecked())
        self.assertFalse(params.get_bool(connect.PREF, False))
        self.assertIn(KINDS["workspace"], self.questions()[0])
        self.answer = True
        d.connect_check.setChecked(True)
        self.assertTrue(params.get_bool(connect.PREF, False))
        d.connect_check.setChecked(False)

    def test_the_update_check_shows_and_asks_what_is_true(self):
        self.start_asking(answer=False)
        d = self.dialog()
        self.assertFalse(d.update_check.isChecked())     # on by default, but never allowed
        d.update_check.click()
        self.assertFalse(d.update_check.isChecked())
        self.assertIn(KINDS["version"], self.questions()[0])
        d._save()
        self.assertTrue(params.get_bool(updates.PREF, True))    # the user's switch isn't changed by a missing yes
        self.answer = True
        d = self.dialog()
        d.update_check.click()
        self.assertTrue(d.update_check.isChecked())
        self.assertIn("update check only", d.consent_list.item(0).text())
        d.update_check.click()
        d._save()
        self.assertFalse(params.get_bool(updates.PREF, True))
        d = self.dialog()                                       # switched off, but allowed: a click needs no question
        self.assertFalse(d.update_check.isChecked())
        d.update_check.click()
        d._save()
        self.assertTrue(params.get_bool(updates.PREF, False))
        self.assertEqual(len(self.asked), 2)

    def test_allowing_originshape_shows_that_the_update_check_runs(self):
        self.start_asking(answer=True)
        d = self.dialog()
        self.assertFalse(d.update_check.isChecked())
        self.assertTrue(d._may_sign_in())
        self.assertTrue(d.update_check.isChecked())

    def test_sharing_the_chats_is_switched_in_the_settings(self):
        self.start_asking(answer=False)
        d = self.dialog([_own()])
        self.assertFalse(d.share_check.isChecked())
        d.share_check.click()                                   # OriginShape isn't allowed yet: the whole question, a no
        self.assertEqual((len(self.asked), d.share_check.isChecked()), (1, False))
        self.assertFalse(data_consent.shares_chats())
        self.answer = True
        d.share_check.click()
        self.assertEqual((len(self.asked), d.share_check.isChecked()), (2, True))
        self.assertTrue(data_consent.shares_chats())
        d.share_check.click()                                   # off, at once, without Save; the account stays allowed
        self.assertFalse(data_consent.shares_chats())
        self.assertTrue(data_consent.allowed(data_consent.account_service()))
        self.assertIn("without a copy of your chats", d.consent_list.item(0).text())
        d.share_check.click()                                   # and on again, without a question
        self.assertTrue(data_consent.shares_chats())
        self.assertEqual(len(self.asked), 2)
        with mock.patch.object(params, "add_data_consent", side_effect=PermissionError(13, "busy")):
            d.share_check.click()
        self.assertTrue(d.share_check.isChecked())              # not saved: still shown as it is
        self.assertIn("Could not change what you share", d.save_label.text())

    def test_taking_a_yes_back(self):
        self.start_asking(answer=True)
        data_consent.allow(data_consent.service_for(_own()))
        data_consent.allow(data_consent.account_service())
        d = self.dialog([_own()])
        self.assertEqual(d.consent_list.count(), 2)
        self.assertTrue(d.update_check.isChecked())
        self.assertFalse(d.consent_remove_btn.isEnabled())
        d.consent_list.setCurrentRow(1)
        d.consent_remove_btn.click()
        self.assertFalse(data_consent.allowed(data_consent.account_service()))
        self.assertTrue(data_consent.allowed(data_consent.service_for(_own())))
        self.assertFalse(d.update_check.isChecked())
        d.consent_list.setCurrentRow(0)
        d.consent_remove_btn.click()
        self.assertEqual(d.consent_list.count(), 0)
        self.assertFalse(d.consent_empty.isHidden())


class WorkspaceTest(_Asking, _PanelCase):
    def setUp(self):
        super().setUp()
        self.loop = mock.Mock()
        patcher = mock.patch.object(connect, "Loop", return_value=self.loop)
        self.Loop = patcher.start()
        self.addCleanup(patcher.stop)
        params.set_bool(connect.PREF, True)
        self.start_asking()

    def connector(self):
        connector = connect_gui.WorkspaceConnector(self.panel())
        self.addCleanup(connector.shutdown)
        return connector

    def test_it_connects_only_when_allowed_and_stops_when_taken_back(self):
        connector = self.connector()
        self.Loop.assert_not_called()
        self.assertEqual(connector.state[0], "blocked")
        data_consent.allow(data_consent.account_service())          # the account, but not the workspace
        connector.apply_setting()
        self.Loop.assert_not_called()
        data_consent.allow(data_consent.account_service(WORKSPACE_KINDS))
        connector.apply_setting()
        self.loop.start.assert_called_once_with()
        data_consent_gui.withdraw(data_consent.account_service().key)
        self.loop.stop.assert_called_once_with()
        self.assertEqual(connector.state[0], "blocked")
        params.set_bool(connect.PREF, False)
        connector.apply_setting()
        self.assertEqual(connector.state[0], "off")

    def test_a_running_loop_never_reaches_a_server_that_was_not_allowed(self):
        with self.assertRaises(transport.NotAllowed):
            connect_gui.WorkspaceConnector._session()


class ChecksMenuTest(_Asking, unittest.TestCase):
    def test_check_for_updates_asks_first(self):
        from freecad.Oscar import commands

        self.addCleanup(params.restore_state, params.backup_state())
        self.start_asking(answer=False)
        with mock.patch.object(updates, "fetch") as fetch, \
                mock.patch.object(commands, "Gui", mock.Mock(**{"getMainWindow.return_value": None})):
            commands.check_for_updates()
        self.assertEqual(len(self.asked), 1)
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
