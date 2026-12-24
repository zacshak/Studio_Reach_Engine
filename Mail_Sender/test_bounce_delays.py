import email
import os
import sys
import unittest
from email import policy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bounce_delays  # noqa: E402

NOTICE = """From: mailer-daemon@googlemail.com
Date: Thu, 24 Dec 2026 07:30:00 +0000
Content-Type: multipart/report; boundary=b; report-type=delivery-status

--b
Content-Type: text/plain

Address not found
--b
Content-Type: message/delivery-status

Reporting-MTA: dns; googlemail.com

Final-Recipient: rfc822; Hi@Studio.com
Action: failed
Status: 5.1.1
Diagnostic-Code: smtp; 550 5.1.1 no such user

--b
Content-Type: message/rfc822

From: me@example.com
Date: Tue, 22 Dec 2026 13:00:00 +0530
Subject: hello

hi
--b--
"""


class DelayTest(unittest.TestCase):
    def test_delay_is_measured_from_the_quoted_mail(self):
        msg = email.message_from_string(NOTICE, policy=policy.default)
        (who, action, status, dead, hours, _), = bounce_delays.report(msg)
        self.assertEqual((who, action, status, dead, hours), ("hi@studio.com", "failed", "5.1.1", True, 48.0))


if __name__ == "__main__":
    unittest.main()
