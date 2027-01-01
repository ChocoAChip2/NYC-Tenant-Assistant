"""Stop and the named waiting steps (design choices, Dec 31 2026).

The page asks for the reply in steps. A step is named only as it starts, the
reply comes whole at the end, and pressing Stop loses nothing that was already
being written.
"""

import json
import os
import unittest
from unittest import mock

import retrieval_service
import routes
from supabase_service import SupabaseService
from tests import test_review_regressions as regressions

STEPS = {"Accept": "application/x-ndjson"}
TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "chat.html")


class StepsTests(unittest.TestCase):
    setUp = regressions.ReviewJourneyTests.setUp
    new_chat = regressions.ReviewJourneyTests.new_chat

    def send(self, cid, content, headers=STEPS, **more):
        return self.client.post("/chat/message", headers=headers, json={"conversation_id": cid, "content": content, **more})

    def lines(self, response):
        return [json.loads(line) for line in response.get_data(as_text=True).splitlines()]

    def roles(self, cid):
        return [m["role"] for m in self.service.messages[cid]]

    def test_without_the_law_library_no_source_step_is_claimed(self):
        cid = self.new_chat()
        response = self.send(cid, "No heat")
        *steps, last = self.lines(response)
        self.assertEqual(steps, [{"step": "writing"}])
        self.assertEqual(last["status"], 200)
        self.assertEqual(last["body"]["reply"], self.service.messages[cid][-1]["content"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_checking_sources_is_named_when_the_search_runs(self):
        cid = self.new_chat()
        with mock.patch.object(retrieval_service, "is_enabled", return_value=True), \
                mock.patch.object(retrieval_service.RetrievalService, "search", return_value=[]) as search:
            steps = self.lines(self.send(cid, "No heat"))[:-1]
        self.assertEqual(steps, [{"step": "sources"}, {"step": "writing"}])
        search.assert_called_once()

    def test_other_callers_still_get_one_json_body(self):
        cid = self.new_chat()
        for headers in ({}, {"Accept": "*/*"}, {"Accept": "application/json"}):
            response = self.send(cid, "No heat", headers=headers)
            self.assertTrue(response.is_json)
            self.assertIn("reply", response.get_json())

    def test_a_failure_arrives_as_the_last_line_with_its_status(self):
        cid = self.new_chat()
        last = self.lines(self.send(cid, "Please fail once"))[-1]
        self.assertEqual(last["status"], 503)
        self.assertIn("unavailable", last["body"]["error"])

    def test_bad_requests_are_refused_before_any_step(self):
        self.assertEqual(self.send("", "No heat").status_code, 400)
        self.assertEqual(self.send("someone-elses", "No heat").status_code, 404)

    def test_leaving_at_any_step_still_saves_the_reply(self):
        for read in (1, 2):
            with self.subTest(read=read):
                cid = self.new_chat()

                def steps():
                    yield from ["sources", "writing"]
                    self.service.messages[cid].append({"role": "assistant", "content": "saved"})
                    return {"reply": "saved"}, 200

                with self.app.test_request_context():
                    lines = routes._step_lines(steps())
                    for _ in range(read):
                        next(lines)
                    lines.close()
                self.assertEqual(self.roles(cid), ["assistant"])

    def test_sending_again_after_stop_shows_the_saved_reply_instead_of_asking_twice(self):
        cid = self.new_chat()
        first = self.lines(self.send(cid, "No heat"))[-1]["body"]["reply"]
        with mock.patch.object(self.ai, "generate_reply", side_effect=AssertionError("asked twice")):
            again = self.lines(self.send(cid, "No heat", resend=True))[-1]
        self.assertEqual((again["status"], again["body"]["reply"]), (200, first))
        self.assertEqual(self.roles(cid), ["user", "assistant"])

    def _while_writing(self, cid, *arrivals):
        def reply(messages):
            self.service.messages[cid].extend(arrivals)
            return "late reply"
        return mock.patch.object(self.ai, "generate_reply", side_effect=reply)

    def test_a_message_is_never_answered_twice(self):
        cid = self.new_chat()
        with self._while_writing(cid, {"role": "assistant", "content": "the other reply"}):
            last = self.lines(self.send(cid, "No heat"))[-1]
        self.assertEqual(last["body"]["reply"], "the other reply")
        self.assertEqual(self.roles(cid), ["user", "assistant"])

    def test_a_late_reply_never_lands_under_a_newer_message(self):
        cid = self.new_chat()
        with self._while_writing(cid, {"role": "user", "content": "Never mind, no hot water"}):
            last = self.lines(self.send(cid, "No heat"))[-1]
        self.assertEqual(last["status"], 409)
        self.assertEqual(self.roles(cid), ["user", "user"])

    def test_the_reply_is_kept_when_the_check_cannot_run(self):
        cid = self.new_chat()
        with mock.patch.object(self.service, "latest_messages", side_effect=OSError("down")):
            self.assertEqual(self.lines(self.send(cid, "No heat"))[-1]["status"], 200)
        self.assertEqual(self.roles(cid), ["user", "assistant"])

    def test_latest_messages_come_oldest_first(self):
        client = mock.MagicMock()
        query = client.table.return_value.select.return_value.eq.return_value.order.return_value.order.return_value
        query.limit.return_value.execute.return_value.data = [
            {"id": "2", "role": "assistant", "content": "b"}, {"id": "1", "role": "user", "content": "a"}]
        found = SupabaseService.latest_messages(mock.Mock(), client, "c1", 2)
        self.assertEqual(found, [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])


class StopButtonTests(unittest.TestCase):
    def test_the_page_has_a_named_stop_button_hidden_until_needed(self):
        with open(TEMPLATE, encoding="utf-8") as handle:
            source = handle.read()
        self.assertRegex(source, r'<button id="stop-btn" type="button" aria-label="\{\{ _\("Stop"\) \}\}"[^>]* hidden>')
        self.assertIn("signal: stopper.signal", source)
        self.assertIn('gettext("Working on your reply…")', source)


if __name__ == "__main__":
    unittest.main()
