import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / "Mail_Sender").is_dir()) / "Mail_Sender"))
import bounce_probe as probe

NOTICE = b"""From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>
Subject: Delivery Status Notification (Failure)
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="b"

--b
Content-Type: text/plain

Address not found
--b
Content-Type: message/delivery-status

Reporting-MTA: dns; googlemail.com

Final-Recipient: rfc822; Info@Studio.test
Action: failed
Status: 5.1.1
Diagnostic-Code: smtp; 550 5.1.1 no such
 user

--b--
"""


class BounceProbe(unittest.TestCase):
    def test_reads_a_delivery_notice(self):
        self.assertEqual(probe.parse_bounce(NOTICE),
                         [("info@studio.test", "failed", "5.1.1", "smtp; 550 5.1.1 no such user")])

    def test_ordinary_mail_is_not_a_bounce(self):
        self.assertEqual(probe.parse_bounce(b"From: a@b.test\nSubject: hi\n\nhello"), [])

    def test_never_writes_twice_to_an_address(self):
        with mock.patch.object(probe, "sign_in"), \
                mock.patch.object(probe, "folders", return_value={"\\Sent": "Sent"}), \
                mock.patch.object(probe, "search", side_effect=lambda i, f, k, who: [b"1"] if "old@" in who else []), \
                mock.patch.object(probe.smtplib, "SMTP_SSL") as smtp:
            probe.send_new("me@test.test", "pw", ["old@a.test", "new@b.test"])
        sent = smtp.return_value.__enter__.return_value.send_message.call_args_list
        self.assertEqual([c.args[0]["To"] for c in sent], ["new@b.test"])


if __name__ == "__main__":
    unittest.main()
