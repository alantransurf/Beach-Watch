"""Automated tests for UC5 notifications and the UC3/UC16 dashboard wiring.

Author: Sena Matsuzoe
Run:  python -m unittest test_notifications -v
No network, SMTP server or Supabase account is needed: channels and the
Supabase account are replaced with in-memory fakes.
"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import notifications
from notifications import (
    Alert, AlarmNotifier, ChannelResult, EmailNotifier, NotificationDispatcher, PushNotifier,
    alert_from_section, load_local_channel_settings, save_local_channel_settings,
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


class FakeAlarm:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []
        self.ringing = False

    def available(self):
        return True

    def send(self, alert):
        self.sent.append(alert)
        self.ringing = self.ok
        return ChannelResult(notifications.ALARM, self.ok, "fake alarm" if self.ok else "no sound")

    def dismiss(self):
        was = self.ringing
        self.ringing = False
        return was


class FakePush:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def configured(self, topic=None):
        return bool(topic)

    @staticmethod
    def masked_topic(topic=None):
        return "bw-…xy"

    def send(self, alert, topic=None):
        self.sent.append((alert, topic))
        return ChannelResult(notifications.PUSH, self.ok, "fake ntfy" if self.ok else "HTTP 500")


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


class AlarmTests(unittest.TestCase):
    def test_alarm_repeats_until_dismissed(self):
        beeps = []
        alarm = AlarmNotifier(beep=lambda: beeps.append(1), interval=0.02, max_seconds=10)
        result = alarm.send(make_alert())
        self.assertTrue(result.ok)
        self.assertEqual(result.channel, notifications.ALARM)
        deadline = time.time() + 2
        while len(beeps) < 3 and time.time() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(len(beeps), 3, "alarm should keep sounding")
        self.assertTrue(alarm.ringing)
        self.assertTrue(alarm.dismiss())
        self.assertFalse(alarm.ringing)
        count = len(beeps)
        time.sleep(0.1)
        self.assertEqual(len(beeps), count, "no sound after dismiss")
        self.assertFalse(alarm.dismiss(), "second dismiss reports nothing was ringing")

    def test_second_alert_does_not_start_a_second_alarm(self):
        alarm = AlarmNotifier(beep=lambda: None, interval=0.02, max_seconds=10)
        alarm.send(make_alert())
        first_thread = alarm._thread
        result = alarm.send(make_alert("Waitlist"))
        self.assertTrue(result.ok)
        self.assertIn("already ringing", result.detail)
        self.assertIs(alarm._thread, first_thread)
        alarm.dismiss()

    def test_alarm_stops_at_safety_limit(self):
        alarm = AlarmNotifier(beep=lambda: None, interval=0.01, max_seconds=0.1)
        alarm.send(make_alert())
        deadline = time.time() + 2
        while alarm.ringing and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(alarm.ringing)

    def test_sound_device_failing_later_does_not_crash(self):
        calls = []
        def flaky():
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError("device unplugged")
        alarm = AlarmNotifier(beep=flaky, interval=0.01, max_seconds=5)
        self.assertTrue(alarm.send(make_alert()).ok)
        alarm._thread.join(timeout=2)
        self.assertFalse(alarm.ringing)

    def test_alarm_unavailable_off_windows(self):
        with mock.patch.object(notifications.os, "name", "posix"):
            result = AlarmNotifier().send(make_alert())
        self.assertFalse(result.ok)
        self.assertIn("Windows", result.detail)


class PushTests(unittest.TestCase):
    ENV = {"NTFY_SERVER": "", "NTFY_TOKEN": ""}
    TOPIC = "beachwatch-test-7f3k9q"

    def test_missing_topic_reports_failure(self):
        with mock.patch("requests.post") as post:
            result = PushNotifier().send(make_alert(), None)
        self.assertFalse(result.ok)
        self.assertIn("No push topic", result.detail)
        post.assert_not_called()

    def test_shared_env_topic_is_ignored(self):
        with mock.patch.dict("os.environ", {"NTFY_TOPIC": "everyone-shares-this"}), \
                mock.patch("requests.post") as post:
            result = PushNotifier().send(make_alert())
        self.assertFalse(result.ok)
        post.assert_not_called()

    def test_invalid_topic_is_rejected_without_network(self):
        with mock.patch("requests.post") as post:
            result = PushNotifier().send(make_alert(), "bad/topic?x=1")
        self.assertFalse(result.ok)
        post.assert_not_called()

    def test_http_server_is_rejected(self):
        env = dict(self.ENV, NTFY_SERVER="http://ntfy.example.com")
        with mock.patch.dict("os.environ", env), mock.patch("requests.post") as post:
            result = PushNotifier().send(make_alert(), self.TOPIC)
        self.assertFalse(result.ok)
        post.assert_not_called()

    def test_push_posts_alert_to_ntfy_topic(self):
        with mock.patch.dict("os.environ", self.ENV), mock.patch("requests.post") as post:
            post.return_value.status_code = 200
            result = PushNotifier().send(make_alert(), self.TOPIC)
        self.assertTrue(result.ok)
        self.assertNotIn("7f3k9q", result.detail, "topic must be masked in the UI")
        url = post.call_args[0][0]
        self.assertEqual(url, "https://ntfy.sh/beachwatch-test-7f3k9q")
        kwargs = post.call_args[1]
        self.assertIn("ACCT 300B", kwargs["headers"]["Title"])
        kwargs["headers"]["Title"].encode("ascii")  # headers must be ASCII
        self.assertIn(b"Closed -> Open", kwargs["data"])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertNotIn("Authorization", kwargs["headers"])

    def test_token_is_sent_as_bearer_header(self):
        env = dict(self.ENV, NTFY_TOKEN="tk_abc")
        with mock.patch.dict("os.environ", env), mock.patch("requests.post") as post:
            post.return_value.status_code = 200
            PushNotifier().send(make_alert(), self.TOPIC)
        self.assertEqual(post.call_args[1]["headers"]["Authorization"], "Bearer tk_abc")

    def test_http_error_is_recorded(self):
        with mock.patch.dict("os.environ", self.ENV), mock.patch("requests.post") as post:
            post.return_value.status_code = 429
            result = PushNotifier().send(make_alert(), self.TOPIC)
        self.assertFalse(result.ok)
        self.assertIn("429", result.detail)

    def test_network_error_is_recorded(self):
        import requests
        with mock.patch.dict("os.environ", self.ENV), \
                mock.patch("requests.post", side_effect=requests.ConnectionError("offline")):
            result = PushNotifier().send(make_alert(), self.TOPIC)
        self.assertFalse(result.ok)
        self.assertIn("offline", result.detail)


class FourChannelDispatchTests(unittest.TestCase):
    def make(self, **oks):
        self.desktop = FakeDesktop(oks.get("desktop", True))
        self.email = FakeEmail(oks.get("email", True))
        self.alarm = FakeAlarm(oks.get("alarm", True))
        self.push = FakePush(oks.get("push", True))
        return NotificationDispatcher(self.desktop, self.email, self.alarm, self.push)

    def test_all_four_channels(self):
        dispatcher = self.make()
        report = dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=True,
                                     alarm_enabled=True, push_enabled=True, account_email="a@b.c",
                                     push_topic="beachwatch-mine")
        self.assertEqual(report.summary(), "Desktop OK · Alarm OK · Email OK · Push OK")
        self.assertEqual(self.push.sent[0][1], "beachwatch-mine")

    def test_only_enabled_channels_are_attempted(self):
        dispatcher = self.make()
        report = dispatcher.dispatch(make_alert(), desktop_enabled=False, email_enabled=False,
                                     alarm_enabled=True, push_enabled=False)
        self.assertEqual(report.summary(), "Alarm OK")
        self.assertEqual((len(self.desktop.sent), len(self.email.sent), len(self.push.sent)), (0, 0, 0))

    def test_old_callers_do_not_trigger_new_channels(self):
        dispatcher = self.make()
        dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=True, account_email="a@b.c")
        self.assertEqual((len(self.alarm.sent), len(self.push.sent)), (0, 0))

    def test_push_failure_is_recorded_while_others_succeed(self):
        dispatcher = self.make(push=False)
        report = dispatcher.dispatch(make_alert(), desktop_enabled=True, email_enabled=False,
                                     alarm_enabled=False, push_enabled=True)
        self.assertTrue(report.delivered)
        self.assertEqual(dispatcher.failure_count, 1)
        self.assertIn("Push", dispatcher.last_failure[1])

    def test_channel_status_lists_alarm_and_push(self):
        dispatcher = self.make()
        status = dispatcher.channel_status(desktop_enabled=True, email_enabled=False,
                                           alarm_enabled=True, push_enabled=True,
                                           push_topic="beachwatch-mine")
        self.assertIn("Audible alarm · On", status)
        self.assertIn("Mobile push · On → your ntfy topic bw-…xy", status)
        dispatcher.alarm.ringing = True
        self.assertIn("Audible alarm · RINGING", dispatcher.channel_status(
            desktop_enabled=False, email_enabled=False, alarm_enabled=True))
        plain = NotificationDispatcher(FakeDesktop(), FakeEmail(), FakeAlarm(), PushNotifier())
        self.assertIn("NOT configured", plain.channel_status(
            desktop_enabled=False, email_enabled=False, push_enabled=True))


class LocalSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sub" / "settings.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_are_off_when_file_missing(self):
        self.assertEqual(load_local_channel_settings(self.path),
                         {"notify_alarm": False, "notify_push": False})

    def test_save_and_load_round_trip(self):
        saved = save_local_channel_settings({"notify_alarm": True, "notify_push": False}, self.path)
        self.assertEqual(saved, {"notify_alarm": True, "notify_push": False})
        self.assertEqual(load_local_channel_settings(self.path), saved)

    def test_corrupt_file_falls_back_to_defaults(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(load_local_channel_settings(self.path),
                         {"notify_alarm": False, "notify_push": False})

    def test_wrong_types_are_ignored(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"notify_alarm": "yes", "notify_push": true}', encoding="utf-8")
        self.assertEqual(load_local_channel_settings(self.path),
                         {"notify_alarm": False, "notify_push": True})


class ReviewFixTests(unittest.TestCase):
    def test_test_alert_does_not_block_the_real_alert(self):
        desktop = FakeDesktop()
        dispatcher = NotificationDispatcher(desktop, FakeEmail(), FakeAlarm(), FakePush())
        dispatcher.dispatch(make_alert("Open"), desktop_enabled=True, email_enabled=False, force=True)
        real = dispatcher.dispatch(make_alert("Open"), desktop_enabled=True, email_enabled=False)
        self.assertFalse(real.skipped_duplicate)
        self.assertEqual(len(desktop.sent), 2)

    def test_alarm_cannot_start_after_shutdown(self):
        alarm = AlarmNotifier(beep=lambda: None, interval=0.02, max_seconds=10)
        alarm.shutdown()
        result = alarm.send(make_alert())
        self.assertFalse(result.ok)
        self.assertFalse(alarm.ringing)

    def test_alarm_reports_failure_when_sound_fails_first_time(self):
        def broken():
            raise RuntimeError("no audio device")
        result = AlarmNotifier(beep=broken).send(make_alert())
        self.assertFalse(result.ok)
        self.assertIn("no audio device", result.detail)


class FakeAccount:
    """In-memory stand-in for auth_service.SupabaseAccount."""

    user = {"id": "user-1", "email": "student@example.com"}

    def __init__(self):
        self.watchlist = set()
        self.saved_notifications = []
        self.notification_email = ""
        self.push_topic = ""

    def ensure_push_topic(self, regenerate=False):
        if not self.push_topic or regenerate:
            self.push_topic = f"beachwatch-fake{len(self.push_topic)}{id(self) % 1000}"
            if regenerate:
                self.push_topic += "-new"
        return self.push_topic

    def get_notification_email(self):
        return self.notification_email

    def save_notification_email(self, address):
        if address and "@" not in address:
            raise ValueError("not a valid email address")
        self.notification_email = address
        return address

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
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_path = Path(self.tmp.name) / "notification_settings.json"
        patcher = mock.patch.object(notifications, "LOCAL_SETTINGS_PATH", self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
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
        self.alarm, self.push = FakeAlarm(), FakePush()
        self.dash.notifier = NotificationDispatcher(self.desktop, self.email, self.alarm, self.push)
        self.dash.show_alert = lambda *args: None  # no popup window during tests

    def tearDown(self):
        for pending in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(pending)  # no timer may fire after destroy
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

    def test_uc5_alarm_and_push_switches_are_saved_on_this_computer(self):
        self.assertFalse(self.dash.notify_alarm)
        self.dash.notify_alarm_check.state(["selected"])
        self.dash.notify_push_check.state(["selected"])
        with mock.patch.object(self.app.messagebox, "showinfo"), \
                mock.patch.object(self.app.messagebox, "showerror"), \
                mock.patch.object(self.app.messagebox, "showwarning"):
            self.dash.save_preferences()
        self.assertTrue(self.dash.notify_alarm)
        self.assertTrue(self.dash.notify_push)
        self.assertEqual(load_local_channel_settings(self.settings_path),
                         {"notify_alarm": True, "notify_push": True})

    def test_uc5_test_alert_uses_all_four_channels_and_alarm_can_be_stopped(self):
        self.dash.notify_alarm = True
        self.dash.notify_push = True
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.watch.selection_set("4321")
        self.dash.send_test_alert()
        self.assertTrue(self.pump(lambda: self.dash.test_alerts))
        self.assertEqual((len(self.alarm.sent), len(self.push.sent)), (1, 1))
        self.assertEqual(self.push.sent[0][1], self.account.push_topic, "push goes to this account's topic")
        state = self.dash.test_alerts[0][1]
        for expected in ("Desktop OK", "Alarm OK", "Email OK", "Push OK"):
            self.assertIn(expected, state)
        self.dash.refresh()
        self.assertEqual(str(self.dash.stop_alarm_button.cget("state")), "normal")
        self.assertIn("Audible alarm · RINGING", self.dash.health.cget("text"))
        self.dash.stop_alarm()
        self.assertFalse(self.alarm.ringing)
        self.assertEqual(str(self.dash.stop_alarm_button.cget("state")), "disabled")

    def test_uc5_only_alarm_enabled_still_allows_test_alert(self):
        self.dash.notify_in_app = self.dash.notify_email = False
        self.dash.notify_alarm = True
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.send_test_alert()
        self.assertTrue(self.pump(lambda: self.dash.test_alerts))
        self.assertEqual(len(self.alarm.sent), 1)
        self.assertEqual(len(self.desktop.sent), 0)

    def save_prefs_quietly(self):
        with mock.patch.object(self.app.messagebox, "showinfo"), \
                mock.patch.object(self.app.messagebox, "showerror") as error, \
                mock.patch.object(self.app.messagebox, "showwarning"):
            self.dash.save_preferences()
        return error

    def test_uc5_alert_email_is_saved_to_account_and_used(self):
        self.dash.alert_email_entry.delete(0, "end")
        self.dash.alert_email_entry.insert(0, "alerts@example.com")
        self.save_prefs_quietly()
        self.assertEqual(self.account.notification_email, "alerts@example.com")
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.send_test_alert()
        self.assertTrue(self.pump(lambda: self.dash.test_alerts))
        self.assertEqual(self.email.sent[0][1], "alerts@example.com")

    def test_uc5_blank_alert_email_falls_back_to_account_email(self):
        self.account.notification_email = "old@example.com"
        self.dash.alert_email = "old@example.com"
        self.dash.alert_email_entry.delete(0, "end")
        self.save_prefs_quietly()
        self.assertEqual(self.account.notification_email, "")
        self.assertEqual(self.dash._account_email(), "student@example.com")

    def test_uc5_invalid_alert_email_shows_error_and_saves_nothing(self):
        self.dash.alert_email_entry.insert(0, "not-an-email")
        self.dash.notify_alarm_check.state(["selected"])
        error = self.save_prefs_quietly()
        error.assert_called_once()
        self.assertEqual(self.account.notification_email, "")
        self.assertFalse(self.dash.notify_alarm, "switches are not saved when the email is wrong")

    def test_uc5_alarm_popup_appears_even_with_desktop_off(self):
        shown = []
        self.dash.show_alert = lambda *args: shown.append(args)
        self.dash.notify_in_app = self.dash.notify_email = False
        self.dash.notify_alarm = True
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.send_test_alert()
        self.assertTrue(self.pump(lambda: self.dash.test_alerts))
        self.assertEqual(len(shown), 1, "a popup with Stop alarm must appear")

    def test_uc5_each_account_has_its_own_push_topic(self):
        self.assertTrue(self.dash.push_topic.startswith("beachwatch-"))
        self.assertEqual(self.dash.push_topic_var.get(), self.dash.push_topic)
        self.dash.copy_push_topic()
        self.assertEqual(self.root.clipboard_get(), self.dash.push_topic)
        old = self.dash.push_topic
        with mock.patch.object(self.app.messagebox, "askyesno", return_value=True):
            self.dash.new_push_topic()
        self.assertNotEqual(self.dash.push_topic, old)
        self.assertEqual(self.dash.push_topic_var.get(), self.dash.push_topic)

    def test_uc5_fields_show_values_when_app_has_two_tk_windows(self):
        # The real app opens the account window first and the dashboard second.
        second = tk.Tk()
        second.withdraw()
        try:
            with mock.patch.object(self.app, "MyCSULBAuth") as auth_class:
                auth_class.return_value.is_connected.return_value = False
                auth_class.return_value.context = None
                dash = self.app.BeachWatch(second, self.monitor, self.app.DemoProvider(),
                                           auth=self.account, account_root=self.root,
                                           preferences={"notify_in_app": True})
            for var in (dash.push_topic_var, dash.alert_email_var,
                        dash.notify_alarm_var, dash.notify_push_var):
                self.assertIs(var._root, second, "variable must belong to the dashboard window")
            self.assertTrue(dash.push_topic_var.get().startswith("beachwatch-"))
        finally:
            for pending in second.tk.splitlist(second.tk.call("after", "info")):
                second.after_cancel(pending)
            second.destroy()


class SupabaseAlertEmailTests(unittest.TestCase):
    def make_account(self):
        import auth_service
        with mock.patch.dict("os.environ", {"SUPABASE_URL": "https://x.supabase.co",
                                            "SUPABASE_PUBLISHABLE_KEY": "k"}):
            account = auth_service.SupabaseAccount()
        account.session = {"access_token": "tok"}
        account.user = {"id": "u1", "email": "s@example.com", "user_metadata": {}}
        return account

    def test_save_puts_metadata_and_verifies_read_back(self):
        account = self.make_account()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs.get("payload")))
            return {"id": "u1", "user_metadata": {"notification_email": "a@b.co"}}

        account._request = fake_request
        self.assertEqual(account.save_notification_email(" a@b.co "), "a@b.co")
        self.assertEqual(calls[0], ("PUT", "/auth/v1/user", {"data": {"notification_email": "a@b.co"}}))
        self.assertEqual(calls[1][:2], ("GET", "/auth/v1/user"))
        self.assertEqual(account.get_notification_email(), "a@b.co")

    def test_mismatch_after_save_raises(self):
        import auth_service
        account = self.make_account()
        account._request = lambda method, path, **kw: {"user_metadata": {}}
        with self.assertRaises(auth_service.BeachWatchAuthError):
            account.save_notification_email("a@b.co")

    def test_invalid_address_is_rejected_before_any_request(self):
        import auth_service
        account = self.make_account()
        account._request = mock.Mock()
        with self.assertRaises(auth_service.BeachWatchAuthError):
            account.save_notification_email("no-at-sign")
        account._request.assert_not_called()

    def fake_metadata_server(self, account):
        store = {}

        def fake_request(method, path, **kwargs):
            if method == "PUT":
                store.update(kwargs["payload"]["data"])
            return {"id": account.user["id"], "user_metadata": dict(store)}

        account._request = fake_request
        return store

    def test_push_topic_is_random_saved_and_kept(self):
        account = self.make_account()
        store = self.fake_metadata_server(account)
        topic = account.ensure_push_topic()
        self.assertRegex(topic, r"^beachwatch-[0-9a-f]{20}$")
        self.assertEqual(store["push_topic"], topic)
        self.assertEqual(account.ensure_push_topic(), topic, "existing topic is reused")
        new = account.ensure_push_topic(regenerate=True)
        self.assertNotEqual(new, topic)
        self.assertEqual(store["push_topic"], new)

    def test_two_accounts_get_different_topics(self):
        first, second = self.make_account(), self.make_account()
        self.fake_metadata_server(first)
        self.fake_metadata_server(second)
        self.assertNotEqual(first.ensure_push_topic(), second.ensure_push_topic())

    def test_saved_address_beats_env_fallback(self):
        env = {"SMTP_HOST": "h", "SMTP_USERNAME": "u", "SMTP_PASSWORD": "p",
               "NOTIFY_EMAIL_TO": "dev@example.com"}
        with mock.patch.dict("os.environ", env):
            notifier = EmailNotifier()
        self.assertEqual(notifier.recipient("chosen@example.com"), "chosen@example.com")
        self.assertEqual(notifier.recipient(""), "dev@example.com")


if __name__ == "__main__":
    unittest.main()
