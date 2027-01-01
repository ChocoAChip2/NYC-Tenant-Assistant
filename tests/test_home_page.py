"""The front door is the lookup (street + borough since 2026-10-07); signup lives at /signup.

The lookup needs no account and is the part of the site a general chatbot
can't do, so it is what a first-time visitor sees at /. These tests pin
that, keep old links working (/building, a signup form left open from
before the move), and check that confirmation emails land on /login.
"""

import inspect
from pathlib import Path
import re
from unittest import mock
from tests.app_test_support import SIGNUP_PROFILE
import unittest

import routes
import supabase_service as ss
from tests.test_building_lookup import _CacheIsolation, _client, fake_network
from tests.test_signup_route import _build_test_app


class HomeIsTheLookupTests(_CacheIsolation):
    def test_root_is_the_street_lookup(self):
        # Owner, 2026-10-07: asking for an exact address up front scares
        # people off, so the front door asks for a street and borough; the
        # exact-address lookup is one link away.
        response = _client().get("/")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="street"', body)
        self.assertIn('name="borough"', body)
        self.assertIn('href="/building"', body)
        exact = _client().get("/building").get_data(as_text=True)
        self.assertIn('name="address"', exact)
        self.assertIn("no account needed", exact)

    def test_a_lookup_works_at_the_root(self):
        patcher, _ = fake_network()
        with patcher:
            body = _client().get("/?address=231+echo+pl+bx").get_data(as_text=True)
        self.assertIn("231 ECHO PLACE, Bronx, NY, USA", body)

    def test_old_building_links_still_work(self):
        patcher, _ = fake_network()
        with patcher:
            response = _client().get("/building?address=231+echo+pl+bx")
        self.assertEqual(response.status_code, 200)
        self.assertIn("231 ECHO PLACE", response.get_data(as_text=True))

    def test_lookup_form_still_submits_to_building(self):
        # Shared lookup links keep their /building?address=... shape.
        self.assertIn('action="/building"', _client().get("/building").get_data(as_text=True))

    def test_signup_is_at_signup(self):
        body = _client().get("/signup").get_data(as_text=True)
        self.assertIn('name="password"', body)
        self.assertIn('href="/building"', body)

    def test_a_signup_form_open_from_before_the_move_still_submits(self):
        app = _build_test_app(sign_up_result=True)
        response = app.test_client().post("/", data={"email": "a@example.com", "password": "Hunter22!x", **SIGNUP_PROFILE})
        self.assertEqual(response.status_code, 307)
        self.assertTrue(response.headers["Location"].endswith("/signup"))

    def test_signup_is_still_rate_limited(self):
        source = inspect.getsource(routes)
        at = source.index('@main_bp.route("/signup", methods=["GET", "POST"])')
        self.assertIn('@limiter.limit("10 per minute", methods=["POST"])', source[at:at + 140])


class PublicLogoLinkTests(_CacheIsolation):
    def test_signed_out_logos_point_to_street_search(self):
        client = _client()
        for path in ("/", "/resources"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('class="brand" href="/"', response.get_data(as_text=True))

    def test_signed_in_logos_point_to_chat_without_redirecting_public_pages(self):
        client = _client(logged_in=True)
        for path in ("/", "/resources"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('class="brand" href="/chat"', response.get_data(as_text=True))

    def test_public_logos_use_the_shared_context_value(self):
        templates = Path(routes.__file__).parent / "templates"
        for template in templates.glob("*.html"):
            with self.subTest(template=template.name):
                for logo in re.findall(r'<a\b[^>]*class="brand"[^>]*>', template.read_text()):
                    self.assertNotIn("url_for('main.home')", logo)
        for name in ("area", "building", "resources", "law", "law_index", "learn_more", "privacy"):
            with self.subTest(template=name):
                self.assertRegex((templates / f"{name}.html").read_text(), r'\{\{ site_header\(("[a-z]+")?\) \}\}')
        self.assertIn('class="brand" href="{{ home_url }}"', (templates / "_header.html").read_text())

    def test_every_page_has_the_same_menu_in_the_same_order(self):
        for path in ("/", "/building", "/resources", "/learn-more", "/privacy", "/login", "/signup", "/forgot-password"):
            with self.subTest(path=path):
                body = _client().get(path).get_data(as_text=True)
                menu = re.search(r'<nav class="site-menu".*?</nav>', body, re.S).group(0)
                self.assertEqual(re.findall(r'href="([^"]+)"[^>]*>([^<]+)<', menu),
                                 [("/chat", "Chat"), ("/", "My area"), ("/resources", "Resources")])
                self.assertIn('href="/login">Log in</a>', body)

    def test_every_page_template_has_the_menu_except_before_the_site_opens(self):
        templates = Path(routes.__file__).parent / "templates"
        for template in templates.glob("[a-z]*.html"):
            source = template.read_text()
            if "<html" in source and template.name not in ("coming_soon.html", "team_preview.html"):
                with self.subTest(template=template.name):
                    self.assertTrue("{{ site_header(" in source or '{{ site_menu("chat") }}' in source)

    def test_in_page_search_links_still_point_to_search_when_signed_in(self):
        client = _client(logged_in=True)
        for path, text in (("/building", "Search by street"), ("/resources", "Search your street")):
            with self.subTest(path=path):
                body = client.get(path).get_data(as_text=True)
                self.assertIn(f'<a href="/">{text}</a>', body)

    def test_signed_in_street_search_logo_returns_to_chat(self):
        import account_requirements
        import area_service
        from tests.review_support import MemorySupabase, ReviewAI
        from tests.test_area_lookup import FakeOfficialsClient, fake_get_json

        area_service.clear_caches()
        self.addCleanup(area_service.clear_caches)
        client = _client(logged_in=True)
        service = MemorySupabase()
        service.client = FakeOfficialsClient()
        client.application.config.update(SUPABASE_SERVICE=service, AI_SERVICE=ReviewAI())
        with client.session_transaction() as session:
            account_requirements.record_unknown(session)
        getter, _ = fake_get_json()
        with mock.patch.object(area_service, "_get_json", getter):
            response = client.get("/?street=Echo+Place&borough=Bronx")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Echo Place, Bronx", body)
        target = re.search(r'class="brand" href="([^"]+)"', body).group(1)
        self.assertEqual(target, "/chat")
        self.assertEqual(client.get(target).status_code, 200)


class ConfirmationEmailTests(unittest.TestCase):
    def test_signup_asks_supabase_to_send_confirmations_to_login(self):
        app = _build_test_app(sign_up_result=True)
        app.test_client().post("/signup", data={"email": "a@example.com", "password": "Hunter22!x", **SIGNUP_PROFILE})
        service = app.config["SUPABASE_SERVICE"]
        self.assertEqual(service.redirect_targets, ["http://localhost/login"])

    def _service_with_recording_client(self):
        calls = []

        class Auth:
            def sign_up(self, credentials):
                calls.append(credentials)
                user = type("U", (), {"identities": [{"id": "x"}]})()
                return type("R", (), {"user": user})()

        client = type("C", (), {"auth": Auth()})()
        service = ss.SupabaseService(client=client)
        service._auth_client = lambda: client
        return service, calls

    def test_redirect_is_passed_to_supabase_as_email_redirect_to(self):
        service, calls = self._service_with_recording_client()
        service.sign_up("a@example.com", "Hunter22!x", email_redirect_to="https://x.example/login")
        self.assertEqual(calls[0]["options"], {"email_redirect_to": "https://x.example/login"})

    def test_no_redirect_means_no_options(self):
        service, calls = self._service_with_recording_client()
        service.sign_up("a@example.com", "Hunter22!x")
        self.assertNotIn("options", calls[0])


class ErrorPageTests(unittest.TestCase):
    def test_start_page_link_goes_to_the_new_front_door(self):
        with open(routes.__file__.replace("routes.py", "templates/error.html"), encoding="utf-8") as fh:
            self.assertIn("url_for('main.home')", fh.read())


if __name__ == "__main__":
    unittest.main()
