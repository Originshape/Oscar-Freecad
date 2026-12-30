# SPDX-License-Identifier: Apache-2.0
"""tests/test_provider_keys.py - the API keys of the user's own providers live in the system keychain, never in the
settings file or a copy of it, and none is lost on the way there (``freecad.Oscar.provider_keys``, ``params``)."""

import glob
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD  # noqa: E402

from freecad.Oscar import params, profile_gate, provider_keys, provider_probe, providers, settings_sync  # noqa: E402
from freecad.Oscar.auth import keystore  # noqa: E402
from freecad.Oscar.params import Profile  # noqa: E402

KEY = "sk-ant-api03-" + "Zq7xT2wPk9" * 5
OTHER = "sk-proj-" + "Lm4nB8vCx1" * 5
OLD = {"name": "Work", "provider": "anthropic", "base_url": "https://api.anthropic.com", "model": "m", "api_key": KEY}


class _Settings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="oscar_keys_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.settings = os.path.join(self.tmp, "settings.json")
        patcher = mock.patch.dict(os.environ, {"OSCAR_AI_SETTINGS": self.settings, "OSCAR_CREDENTIAL_STORE": "memory"})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("_MIGRATED", "_move_failed_at"):
            self.addCleanup(setattr, params, name, getattr(params, name))
        params._MIGRATED, params._move_failed_at = True, None
        params._KEYS_MOVED.clear()
        keystore._MEMORY.clear()
        provider_keys.forget()

    def put(self, state, path=None) -> bytes:
        raw = state if isinstance(state, bytes) else json.dumps(state).encode()
        with open(path or self.settings, "wb") as f:
            f.write(raw)
        return raw

    def raw(self, path=None) -> bytes:
        with open(path or self.settings, "rb") as f:
            return f.read()

    def stored(self) -> list[dict]:
        return json.loads(self.raw())["profiles"]

    def entries(self) -> dict:
        return {account: entry.secret for account, entry in keystore._MEMORY.items()}

    def assertNoKeyOnDisk(self, *keys):
        for folder, _dirs, names in os.walk(self.tmp):
            for name in names:
                raw = self.raw(os.path.join(folder, name))
                for key in keys or (KEY, OTHER):
                    self.assertNotIn(key.encode(), raw, name)


class StorageTest(_Settings):
    def test_a_saved_key_is_in_the_keychain_and_not_in_the_file(self):
        params.save_profiles([Profile(name="Work", api_key=f" {KEY} "), Profile(name="Local")])
        work, local = self.stored()
        self.assertEqual(self.entries(), {work["key_ref"]: KEY})
        self.assertNotIn("api_key", work)
        self.assertNotIn("key_ref", local)
        self.assertNoKeyOnDisk()
        provider_keys.forget()                                        # another session
        self.assertEqual([p.api_key for p in params.load_profiles()], [KEY, ""])
        self.assertEqual(params.active_profile().api_key, KEY)
        self.assertEqual(params.profile_by_id(work["id"]).api_key, KEY)

    def test_the_reference_says_nothing_about_the_key(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        ref = self.stored()[0]["key_ref"]
        self.assertRegex(ref, r"\Aprovider-key:[0-9a-f]{32}\Z")
        self.assertNotIn(KEY, repr(keystore._MEMORY[ref]))

    def test_the_keychain_is_asked_once_for_a_key(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        provider_keys.forget()
        with mock.patch.object(keystore, "load_key", wraps=keystore.load_key) as load:
            for _ in range(5):
                params.load_profiles()
                params.get_bool("PanelAutoOpen")
        self.assertEqual(load.call_count, 1)

    def test_a_pref_write_leaves_the_keys_alone(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        before = self.stored()
        provider_keys.forget()
        with mock.patch.object(keystore, "load_key", side_effect=AssertionError("asked the keychain")):
            params.set_int("DockArea", 1)
        self.assertEqual(self.stored(), before)
        self.assertEqual(params.load_profiles()[0].api_key, KEY)

    def test_a_changed_key_replaces_the_old_entry(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        profiles = params.load_profiles()
        profiles[0].set_key(OTHER)
        params.save_profiles(profiles)
        self.assertEqual(list(self.entries().values()), [OTHER])
        self.assertNoKeyOnDisk()

    def test_removing_the_key_or_the_profile_removes_the_entry(self):
        params.save_profiles([Profile(name="Work", api_key=KEY), Profile(name="Second", api_key=OTHER)])
        profiles, _from_file, base = params.load_profiles_for_edit()
        profiles[0].set_key("")
        params.save_profiles(profiles, active_id=profiles[0].id, base=base)
        self.assertEqual(list(self.entries().values()), [OTHER])
        self.assertEqual([p.api_key for p in params.load_profiles()], ["", OTHER])
        params.save_profiles(params.load_profiles()[:1])
        self.assertEqual(self.entries(), {})

    def test_two_profiles_with_one_key_share_the_entry_until_both_are_gone(self):
        params.save_profiles([Profile(name="A", api_key=KEY), Profile(name="B", api_key=KEY)])
        self.assertEqual(len(self.entries()), 1)
        params.save_profiles(params.load_profiles()[1:])
        self.assertEqual(params.load_profiles()[0].api_key, KEY)
        params.save_profiles([])
        self.assertEqual(self.entries(), {})

    def test_an_entry_deleted_in_the_keychain_itself_is_not_used_again(self):
        params.save_profiles([Profile(name="A", api_key=KEY)])
        keystore._MEMORY.clear()
        params.save_profiles([*params.load_profiles(), Profile(name="B", api_key=KEY)])
        provider_keys.forget()
        self.assertEqual(params.load_profiles()[1].api_key, KEY)

    def test_the_settings_sync_sees_the_key_and_never_writes_it(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])

        def pull(state):
            self.assertEqual(settings_sync.local_secrets(state), (KEY,))
            self.assertTrue(settings_sync.to_wire(state["profiles"][0])["has_key"])
            state["profiles"][0]["model"] = "other"
            return True, None
        params.update_state(pull)
        self.assertEqual((params.load_profiles()[0].model, params.load_profiles()[0].api_key), ("other", KEY))
        self.assertNoKeyOnDisk()

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_without_a_keychain_the_key_goes_to_a_file_only_the_user_can_read(self):
        with mock.patch.dict(os.environ, {"OSCAR_CREDENTIAL_STORE": "auto"}), \
                mock.patch.object(keystore, "_os_backend", return_value=None):
            params.save_profiles([Profile(name="Work", api_key=KEY)])
            provider_keys.forget()
            self.assertEqual(params.load_profiles()[0].api_key, KEY)
            self.assertIn("a file that only your user account can read", provider_keys.storage_note())
            self.assertFalse(keystore.file_notice_pending(), "that notice is about the sign-in")
        self.assertNotIn(KEY.encode(), self.raw())
        path = os.path.join(self.tmp, keystore.FILE_NAME)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o077, 0)
        os.unlink(path)
        self.assertEqual(provider_keys.storage_note(), "Your API keys are kept in the system keychain.")

    def test_a_provider_key_is_never_taken_for_a_sign_in(self):
        ref = keystore.new_key_ref()
        keystore.save_key(ref, KEY)
        entry = keystore.decode_blob(keystore.encode_blob(keystore.StoredKey("ü key with spaces")))
        self.assertEqual((type(entry), entry.secret), (keystore.StoredKey, "ü key with spaces"))
        with mock.patch.object(keystore, "account_name", return_value=ref):
            self.assertIsNone(keystore.load("https://api.example.com"))


class MovingOldKeysTest(_Settings):
    """A settings file from an older Oscar has the keys in plain text, and so do its copies."""

    def test_the_first_read_moves_them(self):
        self.put({"profiles": [OLD, dict(OLD, name="Second", api_key=OTHER)], "active_profile": "Second",
                  "prefs": {"DockArea": 1}, "unknown": 5})
        self.assertEqual([p.api_key for p in params.load_profiles()], [KEY, OTHER])
        self.assertNoKeyOnDisk()
        self.assertEqual(sorted(self.entries().values()), sorted([KEY, OTHER]))
        state = json.loads(self.raw())
        self.assertEqual((state["active_profile"], state["prefs"]["DockArea"], state["unknown"]), ("Second", 1, 5))
        self.assertEqual(params.active_profile().api_key, OTHER)
        provider_keys.forget()
        self.assertEqual([p.api_key for p in params.load_profiles()], [KEY, OTHER])

    def test_any_write_moves_them_too(self):
        self.put({"profiles": [OLD]})
        params.set_bool("PanelAutoOpen", True)
        self.assertNoKeyOnDisk()
        self.assertEqual(params.load_profiles()[0].api_key, KEY)

    def test_the_copies_beside_the_file_lose_their_keys(self):
        self.put({"profiles": [dict(OLD, api_key="")]})
        self.put({"profiles": [dict(OLD, api_key=OTHER)]}, self.settings + ".bak")
        damaged = self.put(json.dumps({"profiles": [OLD], "prefs": {}}).encode()[:-4], self.settings + ".corrupt-20250101000000")
        params.load_profiles()
        self.assertNoKeyOnDisk()
        self.assertEqual(json.loads(self.raw(self.settings + ".bak"))["profiles"][0]["name"], "Work")
        # the damaged file may be the only place a key was left in: it can still be put back by hand
        self.assertEqual(list(self.entries().values()), [KEY])
        ref = next(iter(self.entries()))
        self.assertEqual(self.raw(self.settings + ".corrupt-20250101000000"),
                         damaged.replace(b'"api_key": "' + KEY.encode(), b'"key_ref": "' + ref.encode()))

    def test_a_damaged_file_is_copied_without_its_keys(self):
        self.put(json.dumps({"profiles": [OLD, dict(OLD, api_key=OTHER)]}).encode()[:-30])   # cut inside the second key
        params.set_bool("PanelAutoOpen", True)
        (backup,) = glob.glob(self.settings + ".corrupt-*")
        self.assertNoKeyOnDisk(KEY, OTHER[:20])
        self.assertIn(b'"key_ref": "provider-key:', self.raw(backup))
        self.assertEqual(list(self.entries().values()), [KEY])

    def test_a_damaged_file_loses_its_keys_without_a_write(self):
        self.put(json.dumps({"profiles": [OLD]}).encode()[:-3])
        self.assertEqual(params.load_profiles(), [])
        self.assertNoKeyOnDisk()
        self.assertEqual(list(self.entries().values()), [KEY])

    def test_freecads_own_parameters_lose_theirs(self):
        group = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/Oscar")
        before = group.GetString("Profiles", "")
        self.addCleanup(group.SetString if before else lambda name, _value: group.RemString(name), "Profiles", before)
        group.SetString("Profiles", json.dumps([OLD]))
        params._MIGRATED = False
        self.assertEqual([(p.name, p.api_key) for p in params.load_profiles()], [("Work", KEY)])   # the import
        self.assertEqual(json.loads(group.GetString("Profiles", ""))[0]["name"], "Work")
        self.assertNotIn(KEY, group.GetString("Profiles", ""))
        self.assertNoKeyOnDisk()

    def test_a_worker_thread_leaves_freecads_parameters_to_the_main_thread(self):
        self.put({"profiles": [OLD]})
        with mock.patch.object(params, "_redact_user_parameters") as redact:
            thread = threading.Thread(target=params.load_profiles)
            thread.start()
            thread.join(30)
            redact.assert_not_called()
            params.load_profiles()
            redact.assert_called_once()
            params.load_profiles()
            redact.assert_called_once()

    def test_redact(self):
        for raw, clean in ((b'{"api_key": ""}', b'{"api_key": ""}'), (b'{"api_key" :"a\\"b"}', b'{"key_ref" :""}'),
                           (b'{"api_key": "cut', b'{"api_key": ""'), (b'{"api_key": "cut\\', b'{"api_key": ""'),
                           (b'{"api_key": null, "x": "api_key"}', b'{"api_key": null, "x": "api_key"}'),
                           (b'\xff{"api_key": "\xff"}', b'\xff{"api_key": ""}')):
            with self.subTest(raw=raw):
                self.assertEqual(provider_keys.redact(raw), clean)
        self.assertEqual(self.entries(), {})


class FailureTest(_Settings):
    """Whatever the keychain does, no key is lost and none is written to the settings file."""

    def broken(self, name="save_key", **kwargs):
        return mock.patch.object(keystore, name, **(kwargs or {"side_effect": keystore.KeystoreError("no")}))

    def test_a_key_that_cannot_be_saved_changes_nothing(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        raw, entries = self.raw(), self.entries()
        profiles = params.load_profiles()
        profiles[0].set_key(OTHER)
        for broken in (self.broken(), self.broken("save_key", return_value="memory")):   # refused; or said yes and kept nothing
            with broken, self.assertRaises(OSError) as caught:
                params.save_profiles(profiles)
            self.assertIn("nothing was changed", str(caught.exception))
            self.assertNotIn(OTHER, str(caught.exception))
            self.assertEqual((self.raw(), self.entries()), (raw, entries))

    def test_a_file_that_cannot_be_written_keeps_the_old_keys_and_drops_the_new(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        raw, entries = self.raw(), self.entries()
        profiles = params.load_profiles()
        profiles[0].set_key(OTHER)
        with mock.patch.object(params, "_replace_file", side_effect=PermissionError(13, "no")), self.assertRaises(OSError):
            params.save_profiles(profiles)
        self.assertEqual((self.raw(), self.entries()), (raw, entries))
        self.assertEqual(params.load_profiles()[0].api_key, KEY)

    def test_old_keys_stay_where_they_are_until_the_keychain_takes_them(self):
        raw = self.put({"profiles": [OLD]})
        with self.broken():
            self.assertEqual(params.load_profiles()[0].api_key, KEY)
            self.assertEqual(params.load_profiles()[0].api_key, KEY)
        self.assertEqual(self.raw(), raw)
        params._move_failed_at -= params._MOVE_RETRY_S
        self.assertEqual(params.load_profiles()[0].api_key, KEY)
        self.assertNoKeyOnDisk()

    def test_a_key_that_cannot_be_read_is_not_a_removed_key(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        provider_keys.forget()
        for broken in (self.broken("load_key"), self.broken("load_key", return_value="")):
            with broken:
                provider_keys.retry()
                profiles, _from_file, base = params.load_profiles_for_edit()
                self.assertEqual(profiles[0].api_key, "")
                profiles[0].name = "Renamed"
                profiles[0].set_key("")                               # the dialog stores its empty field
                params.save_profiles(profiles, active_id=profiles[0].id, base=base)
                params.update_state(lambda state: (True, None))
            self.assertEqual(list(self.entries().values()), [KEY])
        params.save_profiles(profiles)                                # loaded while locked, saved after
        provider_keys.retry()
        self.assertEqual([(p.name, p.api_key) for p in params.load_profiles()], [("Renamed", KEY)])

    def test_a_profile_whose_key_cannot_be_read_is_not_used(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        provider_keys.forget()
        with self.broken("load_key"), mock.patch.object(provider_probe.requests, "get", side_effect=AssertionError("sent")):
            profile = params.active_profile()
            code, text = profile_gate.refusal(profile)
            self.assertEqual(code, "key_unreadable")
            self.assertIn("Unlock the keychain", text)
            with self.assertRaises(providers.ProviderError) as caught:
                providers.make_provider(profile)
            self.assertEqual((caught.exception.code, str(caught.exception)), ("key_unreadable", text))
            self.assertEqual(providers.list_models(profile), ([], text))
            self.assertEqual(provider_probe.probe(profile), {})
            ok, message, _checks = settings_sync.run_profile_test(profile.id, run=lambda *a, **k: self.fail("sent"))
            self.assertEqual((ok, message), (False, text))
            self.assertTrue(settings_sync.to_wire({"key_ref": profile.key_ref})["has_key"])
        provider_keys.retry()
        self.assertEqual(profile_gate.refusal(params.active_profile()), ("", ""))

    def test_a_new_key_replaces_one_that_cannot_be_read(self):
        params.save_profiles([Profile(name="Work", api_key=KEY)])
        provider_keys.forget()
        with self.broken("load_key", return_value=""):
            profiles = params.load_profiles()
        profiles[0].set_key(OTHER)
        params.save_profiles(profiles)
        self.assertEqual(list(self.entries().values()), [OTHER])


class NoServiceTest(unittest.TestCase):
    """Oscar never fills in a provider or an address the user didn't choose."""

    def test_a_profile_without_a_service_gets_no_request(self):
        for profile in (Profile(name="A", provider="", base_url="", model=""),
                        Profile(name="B", provider="openai_compat", base_url=" ", model="m", api_key=KEY)):
            with self.subTest(profile.name), \
                    mock.patch.object(provider_probe.requests, "get", side_effect=AssertionError("sent")):
                code, text = profile_gate.refusal(profile)
                self.assertEqual(code, "no_service")
                self.assertIn(f"“{profile.name}”", text)
                with self.assertRaises(providers.ProviderError):
                    providers.make_provider(profile)
                self.assertEqual(providers.list_models(profile), ([], text))
                self.assertEqual(provider_probe.probe(profile), {})
        self.assertEqual(profile_gate.refusal(Profile(name="C", provider="openai_compat", base_url="http://localhost:1/v1")),
                         ("", ""))


if __name__ == "__main__":
    unittest.main()
