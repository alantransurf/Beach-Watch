"""Automated tests for UC5 notifications and the UC3/UC16 dashboard wiring.

Author: Sena Matsuzoe
Run:  python -m unittest test_notifications -v
No network, SMTP server or Supabase account is needed: channels and the
Supabase account are replaced with in-memory fakes.
"""
from __future__ import annotations

import sqlite3
import time
import tkinter as tk
import unittest
from datetime import datetime
from unittest import mock

import notifications
from notifications import (
    Alert, ChannelResult, EmailNotifier, NotificationDispatcher, alert_from_section,
)


class FakeDesktop:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def available(self):
        return True

    def send(self, alert):
        self.sent.append(alert)
        return ChannelResult(notifications.DESKTOP, self.ok, "fake toast" if self.ok else "no display")


class FakeEmail:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def configured(self):
        return True

    def recipient(self, account_email):
        return account_email

    def send(self, alert, account_email):
        self.sent.append((alert, account_email))
        return ChannelResult(notifications.EMAIL, self.ok, "fake smtp" if self.ok else "auth failed")


def make_alert(after="Open"):
    return Alert("4321", "ACCT 300B", "03", "INTERMEDIATE ACCOUNTING", "Closed", after,
                 datetime(2026, 12, 12, 13, 5, 0))


class AlertContentTests(unittest.TestCase):
    def test_alert_identifies_course_section_status_and_time(self):
        body = make_alert().body
        for expected in ("ACCT 300B", "Section 03", "class #4321", "Closed -> Open", "Dec 12, 2026"):
            self.assertIn(expected, body)
        self.assertIn("is now Open", make_alert().subject)


class DispatcherTests(unittest.TestCase):
    def test_sends_only_enabled_channels(self):
        desktop, email = FakeDesktop(), FakeEmail()
        dispatcher = NotificationDispatcher(desktop, email)
        report = dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=False)
        self.assertEqual(len(desktop.sent), 1)
        self.assertEqual(len(email.sent), 0)
        self.assertEqual(report.summary(), "Desktop OK")

    def test_email_goes_to_account_address(self):
        email = FakeEmail()
        dispatcher = NotificationDispatcher(FakeDesktop(), email)
        dispatcher.dispatch(make_alert(), desktop_enabled=False, email_enabled=True,
                            account_email="student@student.csulb.edu")
        self.assertEqual(email.sent[0][1], "student@student.csulb.edu")

    def test_duplicate_status_is_not_sent_twice(self):
        desktop = FakeDesktop()
        dispatcher = NotificationDispatcher(desktop, FakeEmail())
        dispatcher.dispatch(make_alert("Open"), desktop_enabled=True, email_enabled=False)
        second = dispatcher.dispatch(make_alert("Open"), desktop_enabled=True, email_enabled=False)
        self.assertTrue(second.skipped_duplicate)
        self.assertEqual(len(desktop.sent), 1)
        third = dispatcher.dispatch(make_alert("Waitlist"), desktop_enabled=True, email_enabled=False)
        self.assertFalse(third.skipped_duplicate)
        self.assertEqual(len(desktop.sent), 2)

    def test_test_alert_bypasses_duplicate_check(self):
        desktop = FakeDesktop()
        dispatcher = NotificationDispatcher(desktop, FakeEmail())
        dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=False)
        dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=False, force=True)
        self.assertEqual(len(desktop.sent), 2)

    def test_failed_channel_is_recorded_and_other_channel_still_used(self):
        dispatcher = NotificationDispatcher(FakeDesktop(ok=False), FakeEmail(ok=True))
        report = dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=True,
                                     account_email="a@b.c")
        self.assertTrue(report.delivered)
        self.assertEqual(report.summary(), "Desktop FAILED · Email OK")
        self.assertEqual(dispatcher.failure_count, 1)
        self.assertIn("Desktop", dispatcher.last_failure[1])
        self.assertIn("Email", dispatcher.last_success[1])

    def test_all_channels_failing_allows_retry(self):
        dispatcher = NotificationDispatcher(FakeDesktop(ok=False), FakeEmail(ok=False))
        first = dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=True,
                                    account_email="a@b.c")
        self.assertFalse(first.delivered)
        self.assertFalse(dispatcher.is_duplicate(make_alert()))

    def test_unconfigured_email_reports_failure_instead_of_crashing(self):
        with mock.patch.dict("os.environ", {"SMTP_HOST": "", "SMTP_USERNAME": "",
                                            "SMTP_PASSWORD": ""}):
            result = EmailNotifier().send(make_alert(), "a@b.c")
        self.assertFalse(result.ok)
        self.assertIn("not configured", result.detail)

    def test_email_message_is_built_and_sent_over_starttls(self):
        env = {"SMTP_HOST": "smtp.example.com", "SMTP_PORT": "587",
               "SMTP_USERNAME": "bot@example.com", "SMTP_PASSWORD": "x",
               "NOTIFY_EMAIL_TO": ""}
        with mock.patch.dict("os.environ", env), mock.patch("smtplib.SMTP") as smtp_class:
            result = EmailNotifier().send(make_alert(), "student@example.com")
        self.assertTrue(result.ok)
        smtp = smtp_class.return_value.__enter__.return_value
        smtp.starttls.assert_called_once()
        message = smtp.send_message.call_args[0][0]
        self.assertEqual(message["To"], "student@example.com")
        self.assertIn("ACCT 300B", message["Subject"])


class FakeAccount:
    """In-memory stand-in for auth_service.SupabaseAccount."""

    user = {"id": "user-1", "email": "student@example.com"}

    def __init__(self):
        self.watchlist = set()
        self.saved_notifications = []

    def get_course_catalog(self, semester_id=1):
        return [
            {"id": 35, "class_nbr": "4321", "subject": "ACCT", "catalog_nbr": "300B",
             "title": "INTERMEDIATE ACCOUNTING", "section_nbr": "03", "status": "Closed"},
            {"id": 36, "class_nbr": "4322", "subject": "CECS", "catalog_nbr": "323",
             "title": "DATABASE FUNDAMENTALS", "section_nbr": "04", "status": "Open"},
        ]

    def add_watchlist_section(self, section):
        self.watchlist.add(section.class_number)

    def remove_watchlist_section(self, class_number):
        self.watchlist.discard(class_number)

    def save_monitoring_preferences(self, **values):
        return values

    def add_availability_notification(self, section, before, after, delivery="", title_prefix=""):
        self.saved_notifications.append((section.class_number, before, after, delivery, title_prefix))

    def get_notification_history(self, limit=100):
        return [{"id": i, "created_at": "2026-12-12T21:00:00", "title": "t", "message": n[3]}
                for i, n in enumerate(self.saved_notifications)]


class DashboardIntegrationTests(unittest.TestCase):
    def setUp(self):
        import beachwatch_demo as app
        self.app = app
        try:
            self.root = tk.Tk()
        except tk.TclError as error:  # pragma: no cover - headless CI
            self.skipTest(f"Tk unavailable: {error}")
        self.root.withdraw()
        self.account = FakeAccount()
        provider = app.DemoProvider()
        self.monitor = app.Monitor(sqlite3.connect(":memory:"), provider)
        with mock.patch.object(app, "MyCSULBAuth") as auth_class:
            auth_class.return_value.is_connected.return_value = False
            auth_class.return_value.context = None
            self.dash = app.BeachWatch(
                self.root, self.monitor, provider, auth=self.account,
                account_root=self.root,
                preferences={"notify_in_app": True, "notify_email": True},
            )
        self.desktop, self.email = FakeDesktop(), FakeEmail()
        self.dash.notifier = NotificationDispatcher(self.desktop, self.email)
        self.dash.show_alert = lambda *args: None  # no popup window during tests

    def tearDown(self):
        self.root.destroy()
        self.monitor.db.close()

    def pump(self, condition, seconds=5):
        deadline = time.time() + seconds
        while time.time() < deadline:
            self.root.update()
            if condition():
                return True
            time.sleep(0.05)
        return False

    def test_uc3_add_and_remove_watchlist_section(self):
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.assertIn("4321", self.account.watchlist)
        self.assertEqual(self.monitor.watched(), ["4321"])
        self.dash.watch.selection_set("4321")
        self.dash.remove_watch()
        self.assertNotIn("4321", self.account.watchlist)
        self.assertEqual(self.monitor.watched(), [])

    def test_uc5_test_alert_uses_both_channels_and_is_saved(self):
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.watch.selection_set("4321")
        self.dash.send_test_alert()
        self.assertTrue(self.pump(lambda: self.dash.test_alerts))
        self.assertEqual(len(self.desktop.sent), 1)
        self.assertEqual(self.email.sent[0][1], "student@example.com")
        self.assertEqual(self.account.saved_notifications[0][:3], ("4321", "Closed", "Open"))
        state = self.dash.test_alerts[0][1]
        self.assertIn("Desktop OK", state)
        self.assertIn("Email OK", state)
        self.assertIn("Saved", state)

    def test_uc5_monitoring_change_is_delivered_once(self):
        self.dash.selected = "4321"
        self.dash.add_watch()
        provider = self.dash.provider
        provider.session = "Connected"
        self.monitor.check()                 # first observation: Closed
        provider.staged["4321"] = "Open"
        self.monitor.check()                 # change detected: Closed -> Open
        self.dash.refresh()
        self.assertTrue(self.pump(lambda: self.desktop.sent))
        self.pump(lambda: False, seconds=0.5)
        state = self.monitor.db.execute("select status from deliveries").fetchone()[0]
        self.assertIn("Desktop OK", state)
        self.monitor.check()                 # still Open: no new alert
        self.dash.refresh()
        self.pump(lambda: False, seconds=0.5)
        self.assertEqual(len(self.desktop.sent), 1)

    def test_uc16_health_shows_notification_channels_and_failures(self):
        self.dash.notifier = NotificationDispatcher(FakeDesktop(ok=False), FakeEmail())
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.send_test_alert()
        self.assertTrue(self.pump(lambda: self.dash.test_alerts))
        self.dash.refresh()
        text = self.dash.health.cget("text")
        self.assertIn("Desktop alerts · On", text)
        self.assertIn("Email alerts · On", text)
        self.assertIn("Last alert failure", text)
        self.assertIn("Failed deliveries · 1", text)


if __name__ == "__main__":
    unittest.main()
