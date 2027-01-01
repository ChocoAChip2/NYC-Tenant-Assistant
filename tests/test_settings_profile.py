"""Tests for Settings -> "Your details": the name (optional) and date of birth.

Accounts made before sign-up asked for a name had no way to add one.
Settings shows the same three fields, pre-filled when a profile exists, and saves them as the
same encrypted envelope through the tenant's own session.
"""

import json
import os
import unittest
from datetime import date
from unittest import mock

import crypto_service
import profile_service
from tests.test_crypto_service import KEY_A, _configured
from tests.test_signup_profile_and_theme import FakeAI, TEMPLATES

import flask

from routes import main_bp
from tests.app_test_support import configure_test_app, reset_rate_limits


class FakeSupabase:
    def __init__(self, metadata=None, fail_read=False, fail_update=False, new_tokens=("acc-2", "ref-2")):
        self.metadata = metadata
        self.fail_read = fail_read
        self.fail_update = fail_update
        self.new_tokens = new_tokens
        self.updates = []

    def build_user_scoped_client(self, access_token):
        return object()

    def get_pending_account_deletion(self, user_client, user_id):
        return None

    def get_user_metadata(self, access_token):
        if self.fail_read:
            raise RuntimeError("auth down")
        return self.metadata

    def update_user_metadata(self, access_token, refresh_token, metadata):
        if self.fail_update:
            raise RuntimeError("auth down")
        self.updates.append((access_token, refresh_token, metadata))
        return self.new_tokens


def _client(service):
    app = flask.Flask(__name__, template_folder=TEMPLATES)
    app.secret_key = "test-secret"
    app.config["SUPABASE_SERVICE"] = service
    app.config["AI_SERVICE"] = FakeAI()
    app.register_blueprint(main_bp)
    configure_test_app(app)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess.update(user_id="u1", user_email="ana.r@example.com", access_token="acc-1", refresh_token="ref-1")
    return client


FORM = {"first_name": "Ana", "last_name": "Rivera", "date_of_birth": "1990-05-17"}


class _Keys(unittest.TestCase):
    def setUp(self):
        patcher = _configured(f"k1:{KEY_A}", "k1")
        # Cleanups run last-in-first-out: the env must be restored BEFORE
        # the keys are reloaded, or this test's key leaks into the next.
        self.addCleanup(crypto_service.reload_keys)
        patcher.start()
        self.addCleanup(patcher.stop)
        crypto_service.reload_keys()


class SettingsProfileCardTests(_Keys):
    def test_older_account_sees_an_empty_form_inviting_a_name(self):
        body = _client(FakeSupabase(metadata={"email_verified": True})).get("/settings").get_data(as_text=True)
        self.assertIn('id="profile-form"', body)
        self.assertIn("Not on your account yet. Your name is optional.", body)
        self.assertIn('name="first_name" value=""', body)
        self.assertIn("Your details stay confidential.", body)
        latest = profile_service.latest_allowed_birthday(date.today()).isoformat()
        self.assertIn(f'max="{latest}"', body)

    def test_saved_profile_is_prefilled(self):
        metadata = profile_service.to_metadata(profile_service.validate("José", "O'Brien", "1990-05-17"))
        body = _client(FakeSupabase(metadata=metadata)).get("/settings").get_data(as_text=True)
        self.assertIn('value="José"', body)
        self.assertIn('value="O&#39;Brien"', body)
        self.assertIn('value="1990-05-17"', body)
        self.assertIn("Kept with your account. Your name is optional.", body)

    def test_settings_still_render_when_auth_cannot_be_read(self):
        response = _client(FakeSupabase(fail_read=True)).get("/settings")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('id="profile-form"', body)
        # Unknown is not "you have no name": don't tell someone who has one to add one.
        self.assertNotIn("Not on your account yet. Your name is optional.", body)


class SaveProfileTests(_Keys):
    def _post(self, service, **overrides):
        reset_rate_limits()
        client = _client(service)
        response = client.post("/settings/profile", data={**FORM, **overrides})
        with client.session_transaction() as sess:
            return response, dict(sess)

    def test_saves_an_encrypted_envelope(self):
        service = FakeSupabase()
        response, sess = self._post(service)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/settings#profile"))
        (access, refresh, metadata), = service.updates
        self.assertEqual((access, refresh), ("acc-1", "ref-1"))
        self.assertEqual(set(metadata), {"profile"})
        self.assertTrue(crypto_service.is_encrypted(metadata["profile"]))
        self.assertNotIn("Rivera", json.dumps(metadata))
        self.assertEqual(profile_service.read_metadata(metadata),
                         {"first_name": "Ana", "last_name": "Rivera", "date_of_birth": "1990-05-17"})
        self.assertNotIn("first_name", sess)
        self.assertIn("Saved.", str(sess["_flashes"]))

    def test_rotated_tokens_are_kept(self):
        _, sess = self._post(FakeSupabase(new_tokens=("acc-9", "ref-9")))
        self.assertEqual((sess["access_token"], sess["refresh_token"]), ("acc-9", "ref-9"))
        _, sess = self._post(FakeSupabase(new_tokens=None))
        self.assertEqual((sess["access_token"], sess["refresh_token"]), ("acc-1", "ref-1"))

    def test_invalid_input_saves_nothing(self):
        for overrides in ({"last_name": "R1vera"}, {"date_of_birth": "2020-01-01"},
                          {"date_of_birth": "nope"}):
            with self.subTest(overrides=overrides):
                service = FakeSupabase()
                _, sess = self._post(service, **overrides)
                self.assertEqual(service.updates, [])
                self.assertNotIn("first_name", sess)

    def _name_after(self, saved=None, fail_read=False, **form):
        metadata = profile_service.to_metadata(profile_service.validate(*saved, "1990-05-17")) if saved else None
        service = FakeSupabase(metadata=metadata, fail_read=fail_read)
        _, sess = self._post(service, **form)
        if not service.updates:
            return None, sess
        profile = profile_service.read_metadata(service.updates[0][2])
        return (profile["first_name"], profile["last_name"]), sess

    BLANK = {"first_name": "", "last_name": ""}

    def test_an_account_without_a_name_saves_and_shows(self):
        self.assertEqual(self._name_after(**self.BLANK)[0], ("", ""))
        self.assertEqual(self._name_after(first_name="Ana", last_name="")[0], ("Ana", ""))
        nameless = profile_service.to_metadata(profile_service.validate("", "", "1990-05-17"))
        response = _client(FakeSupabase(metadata=nameless)).get("/settings")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="first_name" value="" maxlength="50" autocomplete="given-name">', body)
        self.assertIn('value="1990-05-17"', body)
        self.assertNotIn("None", body[body.index('id="profile-form"'):body.index("Save details")])

    def test_a_saved_name_goes_only_when_the_tenant_could_see_it(self):
        saved = ("Ana", "Rivera")
        self.assertEqual(self._name_after(saved, name_shown="1", **self.BLANK)[0], ("", ""))
        self.assertEqual(self._name_after(saved, **self.BLANK)[0], saved)
        body = _client(FakeSupabase(metadata=profile_service.to_metadata(
            profile_service.validate(*saved, "1990-05-17")))).get("/settings").get_data(as_text=True)
        self.assertIn('name="name_shown" value="1"', body)
        self.assertNotIn("name_shown", _client(FakeSupabase(fail_read=True)).get("/settings").get_data(as_text=True))

    def test_blank_boxes_save_nothing_when_a_saved_name_cannot_be_checked(self):
        name, sess = self._name_after(("Ana", "Rivera"), fail_read=True, **self.BLANK)
        self.assertIsNone(name)
        self.assertIn("couldn't be saved", str(sess["_flashes"]))

    def test_nothing_is_saved_without_encryption(self):
        with mock.patch.dict(os.environ, {"DATA_ENCRYPTION_KEYS": "", "DATA_ENCRYPTION_ACTIVE_KEY_ID": ""}):
            crypto_service.reload_keys()
            service = FakeSupabase()
            _, sess = self._post(service)
        self.assertEqual(service.updates, [])
        self.assertIn("can't be saved right now", str(sess.get("_flashes")))

    def test_an_auth_failure_is_reported(self):
        _, sess = self._post(FakeSupabase(fail_update=True))
        self.assertNotIn("first_name", sess)
        self.assertIn("couldn't be saved", str(sess.get("_flashes")))

    def test_logged_out_is_sent_to_login(self):
        app_client = _client(FakeSupabase())
        with app_client.session_transaction() as sess:
            sess.clear()
        response = app_client.post("/settings/profile", data=FORM)
        self.assertTrue(response.headers["Location"].endswith("/login"))


class ReadMetadataTests(_Keys):
    def test_round_trip_and_garbage(self):
        metadata = profile_service.to_metadata(profile_service.validate("Ana", "Rivera", "1990-05-17"))
        self.assertEqual(profile_service.read_metadata(metadata)["last_name"], "Rivera")
        for bad in (None, [], {"profile": "x"}, {"profile": crypto_service.encrypt("[1, 2]")},
                    {"profile": crypto_service.encrypt(json.dumps({"first_name": "A"}))}):
            with self.subTest(bad=bad):
                self.assertIsNone(profile_service.read_metadata(bad))


if __name__ == "__main__":
    unittest.main()
