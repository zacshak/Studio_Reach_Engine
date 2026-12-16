import os
import smtplib
import tempfile
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import campaign
import mailer

pipeline = campaign.pipeline


class Fake:
    """Stands in for mailer: records sends, hands out accounts."""
    MIN_GAP, MAX_GAP = 1, 1
    MailNotSubmittedError = mailer.MailNotSubmittedError
    gmail_api = mailer.gmail_api
    _pick_sender = staticmethod(mailer._pick_sender)

    def __init__(self, accounts, fail=None):
        self.accounts, self.sent, self.fail = accounts, [], fail

    def load_accounts(self, record=False):
        return list(self.accounts), list(self.accounts)

    def _send(self, user, password, to, subject, body, *, message_id=None, cc=None, **_):
        if self.fail:
            raise self.fail
        self.sent.append(dict(sender=user, to=to, cc=cc, subject=subject, body=body, message_id=message_id))


def account(email, cap):
    return mailer.Account(email, "pw", "google", cap, backend=mailer.gmail_api.APP_PASSWORD)


class CampaignCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for target, name, value in ((pipeline, "TURSO_URL", ""), (pipeline, "_ensured", False),
                                    (pipeline, "DB_PATH", os.path.join(self.temp.name, "t.sqlite")),
                                    (campaign, "_ready", None)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        import sqlite3
        with closing(sqlite3.connect(pipeline.DB_PATH)) as conn:
            conn.execute("CREATE TABLE newly_added (appid INTEGER PRIMARY KEY, success INTEGER, fetched_at TEXT)")
            conn.commit()
        pipeline.init_tracker()
        campaign.ensure_schema()

    def lead(self, lead_id, addresses, status="New", **cols):
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO research_campaign (strategy, id, studio, best_email, mail_status) "
                         "VALUES ('strategy18', ?, ?, ?, ?)", (lead_id, f"Studio {lead_id}", addresses[0][0], status))
            for i, (email, kind) in enumerate(addresses):
                conn.execute("INSERT INTO research_campaign_email (strategy, id, position, email, email_type) "
                             "VALUES ('strategy18', ?, ?, ?, ?)", (lead_id, i, email, kind))
            for name, value in cols.items():
                conn.execute(f"UPDATE research_campaign SET {name}=? WHERE id=?", (value, lead_id))
            conn.commit()

    def row(self, lead_id, columns):
        with closing(pipeline._ro()) as conn:
            return conn.execute(f"SELECT {columns} FROM research_campaign WHERE id=?", (lead_id,)).fetchone()

    def scheduled(self, lead_id, to, cc=None):
        self.lead(lead_id, [(to, "Company")], status="Scheduled", to_email=to, cc_email=cc,
                  mail_subject=f"Hi {lead_id}", mail_body="Body", status_at=f"2026-12-16 00:00:{lead_id:02d}")


class ChooseRecipients(unittest.TestCase):
    def test_to_is_first_valid_and_cc_is_first_other_valid_of_an_allowed_type(self):
        to, cc = campaign.choose_recipients([
            ("a@x.co", "Company", "invalid"), ("support@x.co", "Support", "valid"),
            ("legal@x.co", "Legal/privacy", "valid"), ("press@x.co", "Press", "valid"),
            ("jobs@x.co", "Careers", "valid"), ("amy@x.co", "Personal/named", "valid")])
        self.assertEqual((to, cc), ("support@x.co", "jobs@x.co"))

    def test_no_cc_when_only_support_legal_or_press_remain(self):
        self.assertEqual(campaign.choose_recipients([
            ("a@x.co", "Company", "valid"), ("support@x.co", "Support", "valid"),
            ("legal@x.co", "Legal/privacy", "valid")]), ("a@x.co", None))

    def test_unknown_addresses_are_not_used(self):
        self.assertEqual(campaign.choose_recipients([("a@x.co", "Company", "unknown")]), (None, None))

    def test_label(self):
        self.assertEqual(campaign.campaign_label("strategy18"), "Strategy 18")


class Verify(CampaignCase):
    def run_verify(self, results):
        return campaign.verify(verifier=object(), verify_one=lambda _v, email: (
            {"email": email, "result": results[email], "reason": "r"}, False))

    def test_failed_addresses_are_dropped_and_the_lead_goes_on_with_the_rest(self):
        self.lead(1, [("dead@x.co", "Company"), ("amy@x.co", "Personal/named"), ("jobs@x.co", "Careers")], "Verifying")
        stats = self.run_verify({"dead@x.co": "invalid", "amy@x.co": "valid", "jobs@x.co": "valid"})
        self.assertEqual(stats["accepted"], 1)
        status, to, cc, issue = self.row(1, "mail_status, to_email, cc_email, email_issue")
        self.assertEqual((status, to, cc), ("Accepted", "amy@x.co", "jobs@x.co"))
        self.assertIn("dead@x.co", issue)

    def test_no_working_address_returns_the_lead_to_new_with_the_reason(self):
        self.lead(2, [("dead@x.co", "Company")], "Verifying")
        self.lead(3, [("maybe@x.co", "Company")], "Verifying")
        stats = self.run_verify({"dead@x.co": "invalid", "maybe@x.co": "unknown"})
        self.assertEqual((stats["no_mail"], stats["unverified"]), (1, 1))
        self.assertEqual(self.row(2, "mail_status, to_email")[0:2], ("New", None))
        self.assertTrue(self.row(2, "email_issue")[0].startswith("No working address"))
        self.assertTrue(self.row(3, "email_issue")[0].startswith("Could not verify"))

    def test_leads_not_in_verifying_are_untouched(self):
        self.lead(4, [("a@x.co", "Company")], "New")
        self.assertEqual(sum(self.run_verify({}).values()), 0)
        self.assertEqual(self.row(4, "mail_status")[0], "New")


class Send(CampaignCase):
    def send(self, fake, **kwargs):
        return campaign.send(mailer=fake, sleep=lambda _s: None, **kwargs)

    def test_sends_with_cc_registers_reply_tracking_and_counts_against_the_cap(self):
        self.scheduled(1, "amy@x.co", "jobs@x.co")
        fake = Fake([account("me@mail.co", 20)])
        stats = self.send(fake)
        self.assertEqual(stats["sent"], 1)
        self.assertEqual((fake.sent[0]["to"], fake.sent[0]["cc"]), ("amy@x.co", "jobs@x.co"))
        status, sender, direct = self.row(1, "mail_status, sender, direct_id")
        self.assertEqual((status, sender), ("Sent", "me@mail.co"))
        threads = pipeline.direct_threads()
        self.assertEqual((threads[0][0], threads[0][1], threads[0][4]), (-direct, "amy@x.co", "me@mail.co"))
        self.assertEqual(pipeline.sent_last_24h(), {"me@mail.co": 1})
        with closing(pipeline._ro()) as conn:
            self.assertEqual(conn.execute("SELECT campaign, note FROM direct_outreach").fetchone(),
                             ("Strategy 18", "cc jobs@x.co"))

    def test_stops_when_every_account_is_at_its_cap(self):
        for i in (1, 2, 3):
            self.scheduled(i, f"a{i}@x.co")
        fake = Fake([account("me@mail.co", 2)])
        stats = self.send(fake)
        self.assertEqual((stats["sent"], len(fake.sent)), (2, 2))
        self.assertEqual([self.row(i, "mail_status")[0] for i in (1, 2, 3)], ["Sent", "Sent", "Scheduled"])

    def test_steam_mails_already_sent_today_use_up_the_same_cap(self):
        self.scheduled(1, "a1@x.co")
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO mail_send_log (appid, sender) VALUES (10, 'me@mail.co')")
            conn.commit()
        fake = Fake([account("me@mail.co", 1)])
        self.assertEqual(self.send(fake)["sent"], 0)
        self.assertEqual(self.row(1, "mail_status")[0], "Scheduled")

    def test_dry_run_sends_nothing_and_changes_nothing(self):
        self.scheduled(1, "a1@x.co")
        fake = Fake([account("me@mail.co", 5)])
        self.send(fake, dry_run=True)
        self.assertEqual((fake.sent, self.row(1, "mail_status")[0]), ([], "Scheduled"))

    def test_a_permanent_rejection_returns_the_mail_to_drafted_and_a_temporary_one_to_scheduled(self):
        self.scheduled(1, "a1@x.co")
        fake = Fake([account("me@mail.co", 5)], fail=smtplib.SMTPResponseException(550, b"no"))
        self.assertEqual(self.send(fake)["rejected"], 1)
        self.assertEqual(self.row(1, "mail_status, sender"), ("Drafted", None))
        self.scheduled(2, "a2@x.co")
        fake = Fake([account("me@mail.co", 5)], fail=smtplib.SMTPResponseException(451, b"later"))
        self.assertEqual(self.send(fake)["deferred"], 1)
        self.assertEqual(self.row(2, "mail_status")[0], "Scheduled")

    def test_an_unexplained_failure_leaves_the_mail_in_sending_and_stops_the_run(self):
        self.scheduled(1, "a1@x.co")
        self.scheduled(2, "a2@x.co")
        fake = Fake([account("me@mail.co", 5)], fail=OSError("connection dropped"))
        self.assertEqual(self.send(fake)["uncertain"], 1)
        self.assertEqual([self.row(i, "mail_status")[0] for i in (1, 2)], ["Sending", "Scheduled"])
        campaign.resolve_sending("strategy18", 1, "retry")
        self.assertEqual(self.row(1, "mail_status")[0], "Scheduled")

    def test_an_empty_draft_goes_back_to_accepted(self):
        self.scheduled(1, "a1@x.co")
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET mail_body='' WHERE id=1")
            conn.commit()
        fake = Fake([account("me@mail.co", 5)])
        self.send(fake)
        self.assertEqual((fake.sent, self.row(1, "mail_status")[0]), ([], "Accepted"))

    def test_mark_sent_twice_logs_one_send(self):
        self.scheduled(1, "a1@x.co")
        self.send(Fake([account("me@mail.co", 5)]))
        campaign.mark_sent("strategy18", 1)
        self.assertEqual(pipeline.sent_last_24h(), {"me@mail.co": 1})


class Bounce(CampaignCase):
    def test_a_dead_to_address_marks_the_lead_bounced_and_a_dead_cc_is_only_noted(self):
        self.lead(1, [("amy@x.co", "Company")], "Sent", to_email="amy@x.co", cc_email="jobs@x.co")
        self.lead(2, [("bob@y.co", "Company")], "Sent", to_email="bob@y.co", cc_email="AMY@x.co")
        self.assertEqual(campaign.apply_bounce("Amy@X.co", "550 no such user"), ["strategy18:1", "strategy18:2"])
        self.assertEqual(self.row(1, "mail_status")[0], "Bounced")
        status, issue = self.row(2, "mail_status, email_issue")
        self.assertEqual(status, "Sent")
        self.assertIn("Cc bounced", issue)

    def test_a_report_only_run_changes_nothing(self):
        self.lead(1, [("amy@x.co", "Company")], "Sent", to_email="amy@x.co")
        self.assertEqual(campaign.apply_bounce("amy@x.co", "550", apply=False), ["strategy18:1"])
        self.assertEqual(self.row(1, "mail_status")[0], "Sent")


class Message(unittest.TestCase):
    def test_cc_header_is_set_only_when_given(self):
        build = mailer.gmail_api.build_message
        self.assertEqual(build("me@mail.co", "a@x.co", "s", "b", cc="c@x.co")["Cc"], "c@x.co")
        self.assertIsNone(build("me@mail.co", "a@x.co", "s", "b")["Cc"])


if __name__ == "__main__":
    unittest.main()
