"""Tests for UC4 Availability History.

Run: python -m unittest test_history
"""
import sqlite3
import tempfile
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import availability_history as ah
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


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.app, self.provider, self.monitor = make_monitor()
        self.monitor.watch("4321")

    def tearDown(self):
        self.monitor.db.close()

    def test_change_is_stored_with_previous_new_and_time(self):
        self.monitor.check()
        self.provider.staged["4321"] = "Open"
        self.monitor.check()
        rows = ah.history_rows(self.monitor.db, "4321")
        self.assertEqual(len(rows), 1)
        _, section, at, before, after = rows[0]
        self.assertEqual((section, before, after), ("4321", "Closed", "Open"))
        self.assertIsNotNone(datetime.fromisoformat(at))

    def test_no_change_means_no_history(self):
        self.monitor.check()
        self.monitor.check()
        self.assertEqual(ah.history_rows(self.monitor.db), [])

    def test_order_newest_and_oldest_first(self):
        db = self.monitor.db
        db.executemany("insert into history (section, at, before, after) values (?, ?, ?, ?)", [
            ("4321", "2026-12-12T10:00:00-08:00", "Closed", "Open"),
            ("4321", "2026-12-12T11:00:00-08:00", "Open", "Closed"),
            ("4322", "2026-12-12T12:00:00-08:00", "Open", "Waitlist"),
        ])
        newest = ah.history_rows(db, "4321", newest_first=True)
        oldest = ah.history_rows(db, "4321", newest_first=False)
        self.assertEqual([r[4] for r in newest], ["Closed", "Open"])
        self.assertEqual([r[4] for r in oldest], ["Open", "Closed"])
        self.assertEqual(len(ah.history_rows(db)), 3)

    def test_failed_check_is_not_recorded_as_change(self):
        self.monitor.check()
        self.provider.session = "Expired"
        self.monitor.check()
        self.provider.session = "Connected"
        self.monitor.check()
        self.assertEqual(ah.history_rows(self.monitor.db), [])

    def test_filter_lists_watched_then_sections_with_history(self):
        self.monitor.db.execute("insert into history (section, at, before, after) values "
                                "('9999', '2026-12-12T10:00:00', 'Closed', 'Open')")
        self.assertEqual(ah.history_sections(self.monitor.db, ["4321"]), ["4321", "9999"])

    def test_empty_message(self):
        self.assertIn("No availability changes", ah.empty_history_message("CECS 323 · Section 04"))
        self.assertIn("CECS 323", ah.empty_history_message("CECS 323 · Section 04"))


class HistoryDashboardTests(unittest.TestCase):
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
        try:  # UC16 adds a connectivity probe; keep tests offline when it exists
            import monitoring_health
            conn_patch = mock.patch.object(monitoring_health.ConnectivityMonitor, "_socket_probe", lambda self: True)
            conn_patch.start()
            self.addCleanup(conn_patch.stop)
        except ImportError:
            pass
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

    def test_uc4_history_tab_shows_change_and_empty_message(self):
        self.dash.selected = "4321"
        self.dash.add_watch()
        self.dash.refresh()
        self.assertIn("No availability changes", self.dash.history_status.cget("text"))
        self.toggle_and_change()
        rows = [self.dash.history.item(i, "values") for i in self.dash.history.get_children()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0][2:]), ("Closed", "Open"))
        self.assertIn("1 recorded change", self.dash.history_status.cget("text"))

    def toggle_and_change(self):
        self.dash.toggle_sample_session()
        self.dash.toggle_monitor()
        self.dash.watch.selection_set("4321")
        self.dash.stage_opening()
        self.dash.run_check()
        self.dash.refresh()

    def test_uc4_view_history_filters_to_selected_section(self):
        self.start()
        self.dash.watch.selection_set("4321")
        self.dash.view_history()
        self.assertEqual(self.dash.history_keys[self.dash.history_filter.current()], "4321")

    def test_uc4_stage_alternates_open_and_closed(self):
        self.start()
        self.dash.watch.selection_set("4321")
        self.dash.stage_opening()
        self.dash.run_check()
        self.dash.stage_opening()
        self.dash.run_check()
        self.dash.history_order.current(1)  # oldest first
        self.dash.refresh()
        rows = [self.dash.history.item(i, "values") for i in self.dash.history.get_children()]
        self.assertEqual([r[3] for r in rows], ["Open", "Closed"])

if __name__ == "__main__":
    unittest.main()
