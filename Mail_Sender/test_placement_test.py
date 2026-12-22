import unittest
from email import message_from_string, policy
from unittest.mock import patch

import mailer
import placement_test as pt

EMAILS = ["a@heymeshak.com", "meshakzac@gmail.com", "meshak@xrevise.cc", "b@zacgamedev.com"]


def account(address):
    kind = "microsoft" if "xrevise" in address else "google"
    return mailer.Account(address, "pw", kind, 20, backend=mailer.gmail_api.APP_PASSWORD)


class FakeImap:
    host = "outlook.office365.com"

    def __init__(self, folders):
        self.folders, self.open = folders, None

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" INBOX', b'(\\Junk) "/" "Junk Email"']

    def select(self, folder, readonly=False):
        assert readonly
        self.open = self.folders[folder.strip('"')]
        return "OK", [b"1"]

    def search(self, _charset, *args):
        sender, subject = args[3].strip('"'), args[5].strip('"')
        return "OK", [b"1" if (sender, subject) in self.open else b""]

    def fetch(self, _number, what):
        assert "PEEK" in what
        return "OK", [(b"1", b"Authentication-Results: mx; spf=pass smtp.x; dkim=pass d=x; dmarc=pass\r\n\r\n")]


class PlacementTest(unittest.TestCase):
    def test_only_our_inboxes_and_never_the_sender_itself(self):
        rows = pt.plan([account(e) for e in EMAILS])
        self.assertEqual(len(rows), 8)
        for acct, to, _subject, _body in rows:
            self.assertIn(to, pt.GMAIL_INBOXES + pt.OUTLOOK_INBOXES)
            self.assertNotEqual(to, acct.email)

    def test_find_tells_inbox_from_junk(self):
        rows = pt.plan([account(e) for e in EMAILS[:2]])[2:]
        keys = [(r[0].email, r[2]) for r in rows]
        found = pt.find(FakeImap({"INBOX": [keys[0]], "Junk Email": [keys[1]]}), rows, "21-Dec-2026")
        self.assertEqual(found[keys[0]], ("INBOX", "spf=pass dkim=pass dmarc=pass"))
        self.assertEqual(found[keys[1]][0], "Junk Email")

    def test_missing_auth_header_is_unknown(self):
        self.assertEqual(pt.auth_results(message_from_string("A: b\n\n", policy=policy.default)),
                         "spf=? dkim=? dmarc=?")

    def test_a_failed_send_is_not_retried_and_the_rest_go_out(self):
        accounts, tried = [account(e) for e in EMAILS], []

        def send(acct, to, *_):
            tried.append((acct.email, to))
            if len(tried) == 1:
                raise RuntimeError("refused")
        with patch.object(mailer, "load_accounts", return_value=(accounts, accounts + [
                account("meshakzig@gmail.com"), account("meshakzac@xrevise.cc")])), \
                patch.object(mailer, "_load_env"), patch.object(pt, "send_one", send), \
                patch.object(pt.time, "sleep"), patch.object(pt, "report", return_value=1) as report:
            self.assertEqual(pt.main([]), 0)
        self.assertEqual((len(tried), len(set(tried))), (8, 8))
        self.assertEqual(len(report.call_args.args[1]), 1)


if __name__ == "__main__":
    unittest.main()
