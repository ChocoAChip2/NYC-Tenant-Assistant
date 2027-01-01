"""How replies are shaped and how they sound (rule 2 of the system prompt), and
that neither changed a legal, citation, referral or form rule."""

import hashlib
import unittest

import branding
from ai_service import INTAKE_SYSTEM_PROMPT

RULE_2 = INTAKE_SYSTEM_PROMPT[INTAKE_SYSTEM_PROMPT.index("2. Match each answer"):INTAKE_SYSTEM_PROMPT.index("3. Be concrete and local.")]


class ToneTests(unittest.TestCase):
    start = INTAKE_SYSTEM_PROMPT.index("   TONE. ")
    end = INTAKE_SYSTEM_PROMPT.index("3. Be concrete and local.")
    tone = INTAKE_SYSTEM_PROMPT[start:end]

    def test_frustrated_gets_a_direct_solution_and_confused_gets_an_explanation(self):
        frustrated, confused = self.tone.split("     - Confused")
        self.assertIn("more direct", frustrated)
        self.assertIn("solution", frustrated)
        self.assertIn("don't suggest it again", frustrated)
        self.assertIn("explain more", confused)

    def test_stock_sympathy_is_ruled_out(self):
        self.assertIn('Never use stock sympathy lines such as "I understand where you\'re coming from"', self.tone)

    def test_a_short_reply_still_follows_every_other_rule(self):
        self.assertIn("legal information, sources, disclaimers, referrals and forms still applies in full", self.tone)

    def test_the_tone_rules_are_as_they_were(self):
        self.assertEqual(hashlib.sha256(self.tone.encode()).hexdigest(), "cc5dd94b22dc709c10de6ed0fbd1993447d690d8d35fdefc827397072935d6aa")


class AnswerShapeTests(unittest.TestCase):
    """Short answer, what you can do, official source, talk to a person (Dec 31 2026)."""

    def test_the_four_parts_come_in_order(self):
        found = [RULE_2.index(part) for part in
                 ("- The short answer", "- **What you can do**", "- **Official source**", "- **Talk to a person**")]
        self.assertEqual(found, sorted(found))

    def test_simple_questions_and_forms_stay_plain(self):
        self.assertIn("SIMPLE QUESTIONS", RULE_2)
        self.assertIn("a line or two with no headings", RULE_2)
        self.assertIn("Never use the four parts while you collect details for a form", RULE_2)

    def test_sources_and_contacts_are_never_made_up(self):
        self.assertIn("never write a section number, link or title you were not given", RULE_2)
        self.assertIn("exactly as listed there", RULE_2)
        for resource in branding.HELP_RESOURCES:
            self.assertIn(f"{resource['name']} ({resource['contact']})", INTAKE_SYSTEM_PROMPT)

    def test_the_legal_rules_keep_their_place(self):
        self.assertIn("state that you are not a lawyer, say it here", RULE_2)
        self.assertIn("give rule 7's full list first", RULE_2)

    def test_every_other_rule_is_as_it_was(self):
        """Everything outside rule 2 matches main at 23e6cf0. If you change
        another rule on purpose, update this hash in the same commit."""
        rest = INTAKE_SYSTEM_PROMPT.replace("\n" + RULE_2, "")
        self.assertEqual(hashlib.sha256(rest.encode()).hexdigest(), "f13b8d13ec7d2cac02b5ba60d6275319e416f94a30a37a797e84b64dc24094c2")


if __name__ == "__main__":
    unittest.main()
