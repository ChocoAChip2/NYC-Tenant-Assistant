"""Smoke tests for the redesigned templates/chat.html.

This branch is a visual-only change (no route or service logic touched),
so the main risk is a Jinja/template regression rather than a behavioral
one. These render the real /chat route through Flask's test client with
fake services -- no real Supabase or Gemini call is made.
"""

import os
import re
from html.parser import HTMLParser
import unittest

import flask

from routes import main_bp
from tests.app_test_support import configure_test_app

_TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")


class FakeSupabaseService:
    def __init__(self, conversations=None, archived_conversations=None, messages=None):
        self._conversations = conversations or []
        self._archived_conversations = archived_conversations or []
        self._messages = messages or []

    def build_user_scoped_client(self, access_token):
        return object()  # opaque stand-in; never touched again in these tests

    def list_conversations(self, user_client, archived=False):
        return self._archived_conversations if archived else self._conversations

    def ensure_conversation_for_user(self, user_client, conversation_id, user_id):
        return None

    def fetch_messages_for_conversation(self, user_client, conversation_id):
        return self._messages

    def get_case_context(self, client, conversation_id):
        import case_context
        return {"context": case_context.defaults(), "revision": 0}


class FakeAIService:
    def __init__(self, ready=True):
        self._ready = ready

    def is_ready(self):
        return self._ready


def _build_test_app(supabase_service, ai_service):
    app = flask.Flask(__name__, template_folder=_TEMPLATES_DIR)
    app.secret_key = "test-secret"
    app.config["SUPABASE_SERVICE"] = supabase_service
    app.config["AI_SERVICE"] = ai_service
    app.register_blueprint(main_bp)
    configure_test_app(app)
    return app


def _logged_in_session(client):
    with client.session_transaction() as session:
        session["user_id"] = "user-1"
        session["user_email"] = "tenant@example.com"
        session["access_token"] = "fake-token"


class ElementParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class ChatPageRenderTests(unittest.TestCase):
    def test_mobile_chat_toggle_controls_the_sidebar_and_starts_closed(self):
        app = _build_test_app(FakeSupabaseService(), FakeAIService())
        client = app.test_client()
        _logged_in_session(client)
        elements = ElementParser(client.get("/chat").get_data(as_text=True)).elements
        toggle = next(attrs for tag, attrs in elements if tag == "button" and attrs.get("aria-label") == "Open chats")
        self.assertEqual(toggle["aria-expanded"], "false")
        self.assertEqual(toggle["type"], "button")
        sidebar = next(attrs for tag, attrs in elements if tag == "aside" and attrs.get("id") == toggle["aria-controls"])
        self.assertEqual(sidebar["class"], "sidebar")

    def test_header_new_chat_posts_with_csrf_and_both_existing_hooks(self):
        app = _build_test_app(FakeSupabaseService(), FakeAIService())
        client = app.test_client()
        _logged_in_session(client)
        body = client.get("/chat").get_data(as_text=True)
        header = body[body.index("<header>"):body.index("</header>")]
        form_start = header.index('<form id="header-new-chat"')
        elements = ElementParser(header[form_start:header.index("</form>", form_start)]).elements
        form = elements[0][1]
        self.assertEqual(form["method"], "POST")
        self.assertEqual(form["action"], "/conversations")
        self.assertEqual(form["class"], "new-chat-form")
        self.assertIn("data-new-chat-form", form)
        csrf = next(attrs for tag, attrs in elements if tag == "input" and attrs.get("name") == "csrf_token")
        self.assertEqual(csrf["type"], "hidden")
        self.assertTrue(csrf["value"])
        self.assertIn(csrf["value"], body[body.index('<meta name="csrf-token"'):body.index('<title>')])
        button = next(attrs for tag, attrs in elements if tag == "button")
        self.assertEqual(button["type"], "submit")
        self.assertEqual(button["aria-label"], "New chat")

    def test_active_conversation_renders_message_history(self):
        service = FakeSupabaseService(
            conversations=[{"id": "c1", "title": "Broken heat", "created_at": "", "updated_at": ""}],
            messages=[
                {"role": "user", "content": "My landlord won't fix the heat", "created_at": ""},
                {"role": "assistant", "content": "Here is what NYC law says...", "created_at": ""},
            ],
        )
        app = _build_test_app(service, FakeAIService(ready=True))
        client = app.test_client()
        _logged_in_session(client)

        response = client.get("/chat?conversation_id=c1")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Broken heat", body)
        self.assertIn("My landlord won&#39;t fix the heat", body)
        self.assertIn('class="message user"', body)
        self.assertIn('class="message assistant"', body)
        # No GEMINI_API_KEY warning banner when the AI service is ready.
        self.assertNotIn("The assistant is unavailable right now", body)

    def test_an_empty_conversation_opens_with_the_topics_above_one_composer(self):
        service = FakeSupabaseService(
            conversations=[{"id": "c1", "title": "New conversation", "created_at": "", "updated_at": ""}], messages=[])
        client = _build_test_app(service, FakeAIService(ready=True)).test_client()
        _logged_in_session(client)

        body = client.get("/chat?conversation_id=c1").get_data(as_text=True)

        self.assertIn('<div class="chat-area is-fresh" id="chat-area">', body)
        self.assertEqual(body.count('<form id="chat-form"'), 1)
        self.assertEqual(body.count('id="message-input"'), 1)
        self.assertLess(body.index('id="fresh-greeting"'), body.index('<form id="chat-form"'))
        self.assertIn('id="char-count"', body)
        self.assertIn("leaveFreshChat();", body)

    def test_a_conversation_with_messages_has_no_greeting(self):
        service = FakeSupabaseService(
            conversations=[{"id": "c1", "title": "Broken heat", "created_at": "", "updated_at": ""}],
            messages=[{"role": "user", "content": "No heat", "created_at": ""}],
        )
        app = _build_test_app(service, FakeAIService(ready=True))
        client = app.test_client()
        _logged_in_session(client)

        body = client.get("/chat?conversation_id=c1").get_data(as_text=True)

        self.assertIn('<div class="chat-area" id="chat-area">', body)
        self.assertNotIn('id="fresh-greeting"', body)
        self.assertNotIn("What can I help you with?", body)
        self.assertNotIn("Locked out, or have a court date?", body)
        self.assertEqual(body.count('<form id="chat-form"'), 1)

    def test_archived_conversations_render_in_collapsible_section(self):
        service = FakeSupabaseService(
            conversations=[{"id": "c1", "title": "Active chat", "archived_at": None}],
            archived_conversations=[{"id": "c2", "title": "Old chat", "archived_at": "2026-01-01T00:00:00Z"}],
        )
        app = _build_test_app(service, FakeAIService(ready=True))
        client = app.test_client()
        _logged_in_session(client)

        response = client.get("/chat")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Active chat", body)
        self.assertIn("Old chat", body)
        self.assertIn("Archived (1)", body)

    def test_sidebar_footer_user_menu_present(self):
        app = _build_test_app(FakeSupabaseService(), FakeAIService(ready=True))
        client = app.test_client()
        _logged_in_session(client)

        response = client.get("/chat")

        body = response.get_data(as_text=True)
        self.assertIn('id="user-menu-trigger"', body)
        self.assertIn("tenant@example.com", body)
        self.assertIn("Settings", body)
        self.assertIn("Log out", body)

    def test_ai_not_ready_shows_warning_banner(self):
        app = _build_test_app(FakeSupabaseService(), FakeAIService(ready=False))
        client = app.test_client()
        _logged_in_session(client)

        response = client.get("/chat")

        body = response.get_data(as_text=True)
        self.assertIn("The assistant is unavailable right now", body)
        # Public pages never name the backend's configuration.
        self.assertNotIn("GEMINI", body)

    def test_logged_out_redirects_to_login(self):
        app = _build_test_app(FakeSupabaseService(), FakeAIService())
        client = app.test_client()

        response = client.get("/chat", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/login"))



class StartScreenTests(unittest.TestCase):
    """Everyone starts from "What can I help you with?", four topics, a
    message box and a way to free help (design choices, Dec 31 2026)."""

    QUESTION = '<h1 class="greeting-title">What can I help you with?</h1>'
    EMPTY = {"id": "c1", "title": "New conversation", "created_at": "", "updated_at": ""}
    OTHER = {"id": "c2", "title": "Broken heat", "created_at": "", "updated_at": ""}

    def page(self, path="/chat", **service):
        client = _build_test_app(FakeSupabaseService(**service), FakeAIService(ready=True)).test_client()
        _logged_in_session(client)
        return client.get(path).get_data(as_text=True)

    TOPICS = ["Repairs or no heat", "Eviction or court papers", "Rent or lease", "Security deposit"]

    def assert_start(self, body, box):
        self.assertIn(self.QUESTION, body)
        self.assertEqual(re.findall(r'class="suggestion-chip" data-(?:ask|prompt)="[^"]+">([^<]+)<', body), self.TOPICS)
        order = [body.index(">Security deposit</button>"), body.index(box), body.index("Locked out, or have a court date?")]
        self.assertEqual(order, sorted(order))
        self.assertIn('href="/resources?chip=free_help#free-help"', body)
        self.assertNotIn("Welcome, ", body)

    def test_the_same_start_for_new_and_returning_people(self):
        for name, service in (("no chats", {}), ("other chats", {"conversations": [self.OTHER]}),
                              ("archived only", {"archived_conversations": [self.OTHER]})):
            with self.subTest(name):
                body = self.page(**service)
                self.assert_start(body, '<form id="welcome-form"')
                self.assertNotIn('data-ask="', body)
                self.assertIn("Continue with your building", body)

    def test_an_empty_chat_offers_topics_that_ask_here(self):
        for conversations in ([self.EMPTY], [self.EMPTY, self.OTHER]):
            body = self.page("/chat?conversation_id=c1", conversations=conversations)
            self.assert_start(body, '<form id="chat-form"')
            self.assertNotIn('data-prompt="', body)

    def test_the_free_help_link_lands_on_free_help(self):
        with open(os.path.join(_TEMPLATES_DIR, "resources.html"), encoding="utf-8") as handle:
            self.assertIn('id="free-help" aria-labelledby="help-heading"', handle.read())

    def test_the_welcome_screen_has_a_message_box_for_everyone(self):
        for conversations in ([], [self.OTHER]):
            body = self.page(conversations=conversations)
            self.assertEqual(body.count('<textarea id="welcome-input"'), 1)
            self.assertNotIn('<form id="chat-form"', body)
            form = body[body.index('<form id="welcome-form"'):]
            self.assertIn('name="csrf_token"', form[:form.index("</form>")])

    def test_a_late_or_failed_reply_offers_a_way_to_try_again(self):
        body = self.page("/chat?conversation_id=c1", conversations=[self.EMPTY])
        for text in ("Check for the reply", "Try again", "This message has no reply yet."):
            self.assertIn(text, body)

    def test_waiting_text_is_announced_and_changes_with_time(self):
        body = self.page("/chat?conversation_id=c1", conversations=[self.EMPTY])
        for text in ("Writing your reply", "can take up to a minute", "Taking longer than usual. Please keep"):
            self.assertIn(text, body)
        self.assertIn('waitingText.setAttribute("role", "status")', body)


if __name__ == "__main__":
    unittest.main()
