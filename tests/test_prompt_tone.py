"""The reply tone rules (Dec 30 2026 meeting), and that adding them changed
no legal, citation, referral or form rule in the system prompt."""

import hashlib
import unittest

from ai_service import INTAKE_SYSTEM_PROMPT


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

    def test_the_rest_of_the_prompt_is_as_it_was(self):
        """Everything but the tone block matches main at 88c6b82. If you change
        another rule on purpose, update this hash in the same commit."""
        rest = INTAKE_SYSTEM_PROMPT[:self.start] + INTAKE_SYSTEM_PROMPT[self.end:]
        self.assertEqual(hashlib.sha256(rest.encode()).hexdigest(), "6142f8ef5742e4fde38155d3b14f8e4e1ed2cf8ef9f819390121b61dc9eac4d8")


if __name__ == "__main__":
    unittest.main()
