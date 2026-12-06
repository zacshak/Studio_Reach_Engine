import unittest

from Email_Verifier.verify_list import markdown, parse_emails, verify_all


class FakeVerifier:
    def verify(self, email):
        if email.startswith("boom"):
            raise RuntimeError("timeout")
        if email.startswith("dead"):
            return {"email": email, "result": "invalid", "reason": "550", "source": "smtp", "safe_to_send": False}
        if email.startswith("maybe"):
            return {"email": email, "result": "unknown", "reason": "greylisted", "source": "smtp"}
        return {"email": email, "result": "valid", "reason": "250", "source": "qev", "safe_to_send": "true"}


class VerifyListTest(unittest.TestCase):
    def test_parse_pulls_addresses_out_of_pasted_tables(self):
        text = "| **jobs@Magic.com** (careers); hello@x.gg.\nnone (form only)\njobs@magic.com"
        self.assertEqual(parse_emails(text), ["jobs@magic.com", "hello@x.gg"])
        self.assertEqual(parse_emails(""), [])

    def test_verdicts_and_errors_never_turn_into_send(self):
        rows = verify_all(["ok@a.com", "dead@a.com", "maybe@a.com", "boom@a.com"], FakeVerifier())
        self.assertEqual([r["verdict"] for r in rows], ["send", "do not send", "unknown", "unknown"])
        self.assertIn("error: timeout", rows[3]["reason"])
        self.assertIn("| ok@a.com | send | valid | no | qev | 250 |", markdown(rows))


if __name__ == "__main__":
    unittest.main()
