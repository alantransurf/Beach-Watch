"""Tests for UC16 Monitoring & System Health.

Run: python -m unittest test_monitoring
"""
import sqlite3
import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import monitoring_health as mh
import notifications
from test_notifications import FakeAccount, FakeAlarm, FakeDesktop, FakeEmail, FakePush
from notifications import NotificationDispatcher


def make_monitor():
    import beachwatch_demo as app
    app.SECTIONS.clear()
    app.SECTIONS.update({
        "4321": app.Section("ACCT 300B", "Intermediate Accounting", "03", "4321", "", "Closed"),
        "4322": app.Section("CECS 323", "Database Fundamentals", "04", "4322", "", "Open"),
    })
    provider = app.DemoProvider()
    provider.session = "Connected"
    monitor = app.Monitor(sqlite3.connect(":memory:"), provider)
    return app, provider, monitor


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.app, self.provider, self.monitor = make_monitor()
        self.monitor.watch("4321")
        self.monitor.watch("4322")

    def tearDown(self):
        self.monitor.db.close()

    def info(self, key, **kwargs):
        kwargs.setdefault("interval_seconds", 30)
        kwargs.setdefault("monitoring_active", True)
        return mh.section_health(self.monitor.db, key, **kwargs)

    def test_not_checked_yet(self):
        self.assertEqual(self.info("4321", monitoring_active=False)["state"], "Not checked yet")
        self.assertEqual(self.info("4321", monitoring_active=False)["action"], mh.ACTION_START)

    def test_current_after_successful_check(self):
        self.monitor.check()
        info = self.info("4321")
        self.assertEqual((info["state"], info["observed"], info["action"]), ("Current", "Closed", mh.ACTION_NONE))

    def test_stale_after_three_intervals(self):
        self.monitor.check()
        later = datetime.now().astimezone() + timedelta(seconds=91)
        info = self.info("4321", now=later)
        self.assertEqual(info["state"], "Stale")
        self.assertEqual(info["action"], mh.ACTION_RETRY)
        self.assertEqual(self.info("4321", now=later, monitoring_active=False)["action"], mh.ACTION_START)

    def test_lookup_failure_flags_only_that_section_and_keeps_status(self):
        self.monitor.check()
        self.provider.failing.add("4321")
        self.monitor.check()
        bad, good = self.info("4321"), self.info("4322")
        self.assertEqual((bad["state"], bad["observed"], bad["action"]), ("Lookup failed", "Closed", mh.ACTION_RETRY))
        self.assertEqual(good["state"], "Current")

    def test_network_loss_keeps_last_known_and_monitoring_on(self):
        self.monitor.active = True
        self.monitor.check()
        self.provider.offline = True
        self.monitor.check()
        info = self.info("4321")
        self.assertEqual((info["state"], info["observed"]), ("Offline", "Closed"))
        self.assertEqual(info["action"], mh.ACTION_WAIT_NETWORK)
        self.assertTrue(self.monitor.active)
        self.assertEqual(self.info("4321", online=False)["state"], "Offline")

    def test_session_expired_needs_reconnect(self):
        self.monitor.active = True
        self.monitor.check()
        self.provider.session = "Expired"
        self.monitor.check()
        self.assertFalse(self.monitor.active)
        info = self.info("4321", session_state="Expired")
        self.assertEqual((info["state"], info["action"], info["observed"]),
                         ("Session expired", mh.ACTION_RECONNECT, "Closed"))

    def test_failed_lookup_is_not_recorded_as_change(self):
        self.monitor.check()
        self.provider.failing.add("4321")
        self.monitor.check()
        self.provider.failing.clear()
        self.monitor.check()
        self.assertEqual(self.monitor.db.execute("select count(*) from history").fetchone()[0], 0)

    def test_summary_counts(self):
        counts = mh.summarize([{"state": "Current"}, {"state": "Stale"}, {"state": "Lookup failed"},
                               {"state": "Not checked yet"}])
        self.assertEqual(counts, {"Current": 1, "Stale": 1, "Failing": 1, "Not checked": 1})


class ConnectivityTests(unittest.TestCase):
    def test_probe_success_and_failure(self):
        ok = mh.ConnectivityMonitor(probe=lambda: True)
        self.assertEqual(ok.label(), "Checking…")
        ok.check_now()
        self.assertTrue(ok.is_online)
        self.assertEqual(ok.label(), "Online")

        def fail():
            raise OSError("no route")
        bad = mh.ConnectivityMonitor(probe=fail)
        bad.check_now()
        self.assertFalse(bad.is_online)
        self.assertEqual(bad.label(), "Offline")

    def test_simulated_offline_overrides(self):
        conn = mh.ConnectivityMonitor(probe=lambda: True)
        conn.check_now()
        conn.simulated_offline = True
        self.assertFalse(conn.is_online)
        self.assertEqual(conn.label(), "Offline (simulated)")


class HealthDashboardTests(unittest.TestCase):
    """The real Tk dashboard with fake account/notifiers (no network, no popups)."""

    def setUp(self):
        import beachwatch_demo as app
        self.app = app
        try:
            self.root = tk.Tk()
        except tk.TclError as error:  # pragma: no cover
            self.skipTest(f"Tk unavailable: {error}")
        self.root.withdraw()
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(notifications, "LOCAL_SETTINGS_PATH",
                                    Path(self.tmp.name) / "notification_settings.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        conn_patch = mock.patch.object(mh.ConnectivityMonitor, "_socket_probe", lambda self: True)
        conn_patch.start()
        self.addCleanup(conn_patch.stop)
        self.provider = app.DemoProvider()
        self.monitor = app.Monitor(sqlite3.connect(":memory:"), self.provider)
        with mock.patch.object(app, "MyCSULBAuth") as auth_class:
            auth_class.return_value.is_connected.return_value = False
            auth_class.return_value.context = None
            self.dash = app.BeachWatch(self.root, self.monitor, self.provider, auth=FakeAccount(),
                                       account_root=self.root,
                                       preferences={"notify_in_app": False, "notify_email": False})
        self.dash.notifier = NotificationDispatcher(FakeDesktop(), FakeEmail(), FakeAlarm(), FakePush())
        self.dash.show_alert = lambda *args: None
        self.dash.connectivity.online = True

    def tearDown(self):
        for pending in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(pending)
        self.root.destroy()
        self.monitor.db.close()

    def start(self):
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.toggle_sample_session()
        self.assertEqual(self.provider.session, "Connected")
        self.dash.toggle_monitor()
        self.assertTrue(self.monitor.active)

    def test_uc16_table_and_recovery_after_session_expiry(self):
        self.start()
        self.dash.refresh()
        self.assertEqual(self.dash.section_health.item("4321", "values")[3], "Current")
        self.dash.expire_session()
        self.assertEqual(self.dash.section_health.item("4321", "values")[4], mh.ACTION_RECONNECT)
        self.dash.section_health.selection_set("4321")
        self.dash.do_recovery_action()
        self.assertEqual(self.provider.session, "Connected")
        self.assertTrue(self.monitor.active)
        self.assertEqual(self.dash.section_health.item("4321", "values")[3], "Current")

    def test_uc16_network_loss_and_lookup_failure(self):
        self.start()
        self.dash.toggle_network_loss()
        self.dash.run_check_now()
        values = self.dash.section_health.item("4321", "values")
        self.assertEqual((values[1], values[3]), ("Closed", "Offline"))
        self.assertIn("Offline (simulated)", self.dash.health.cget("text"))
        self.dash.toggle_network_loss()
        self.dash.section_health.selection_set("4321")
        self.dash.toggle_lookup_failure()
        self.dash.run_check_now()
        self.assertEqual(self.dash.section_health.item("4321", "values")[3], "Lookup failed")
        self.dash.toggle_lookup_failure()
        self.dash.do_recovery_action()
        self.assertEqual(self.dash.section_health.item("4321", "values")[3], "Current")


if __name__ == "__main__":
    unittest.main()
