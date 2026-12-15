"""UC16 <- UC1 session link and UC4 Supabase history. No network or browser is used."""
from __future__ import annotations

import sqlite3
import time
import tkinter as tk
import unittest

import availability_history as history
import beachwatch_demo as app
import monitoring_health as health
from csulb_schedule import CsulbScheduleProvider

PAGE = ('<table class="sectionTable"><tr><th>SEC.</th><th>CLASS #</th><th>A</th><th>B</th><th>C</th>'
        '<th>TYPE</th><th>DAYS</th><th>TIME</th><th>OPEN SEATS as of 12/12 05:02:25</th><th>LOC</th>'
        '<th>INSTR</th><th>COMMENT</th></tr>'
        '<tr><th>01</th><td>7994</td><td></td><td></td><td></td><td>SEM</td><td>MW</td><td>1PM</td>'
        '<td>{seat}</td><td>X</td><td>Y</td><td>Z</td></tr></table>')
DOT = '<img alt="Seats available" />'


class FakeMyCSULB:
    """Stands in for MyCSULBAuth: `connected` mirrors is_connected()."""
    def __init__(self):
        self.connected = False
        self.context = None

    def is_connected(self):
        return self.connected

    def close(self, forget=False):
        self.connected = False
        self.context = None

    def keep_alive(self, force=False):
        pass

    def has_saved_session(self):
        return False


class FakeAccount:
    """Stands in for the Supabase account (auth_service.SupabaseAccount)."""
    user = {"id": "user-1", "email": "student@example.edu"}

    def __init__(self, fail=None):
        self.rows, self.fail = [], fail

    def add_availability_history(self, section, before, after, changed_at):
        if self.fail:
            raise RuntimeError(self.fail)
        self.rows.append({"id": len(self.rows) + 1, "class_nbr": section.class_number,
                          "previous_status": before, "new_status": after, "changed_at": changed_at})

    def get_availability_history(self, limit=500):
        if self.fail:
            raise RuntimeError(self.fail)
        return list(self.rows)

    def get_course_catalog(self, semester_id=1):
        return [{"class_nbr": "7994", "subject": "CECS", "catalog_nbr": "100", "title": "CRIT THINK",
                 "section_nbr": "01", "status": "Closed", "id": 1}]

    def get_notification_email(self):
        return ""

    def ensure_push_topic(self):
        return ""

    def get_notification_history(self, limit=100):
        return []

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class SessionStateTests(unittest.TestCase):
    def test_states(self):
        self.assertEqual(health.mycsulb_session_state(True), "Connected")
        self.assertEqual(health.mycsulb_session_state(False, login_pending=True), "Login in progress")
        self.assertEqual(health.mycsulb_session_state(False, was_connected=True), "Expired")
        self.assertEqual(health.mycsulb_session_state(False), "Disconnected")

    def test_section_health_follows_mycsulb(self):
        db = sqlite3.connect(":memory:")
        app.Monitor(db, app.DemoProvider())
        info = health.section_health(db, "7994", mycsulb_state="Disconnected")
        self.assertEqual((info["state"], info["action"]), ("MyCSULB not connected", health.ACTION_CONNECT))
        info = health.section_health(db, "7994", mycsulb_state="Expired")
        self.assertEqual((info["state"], info["action"]), ("Session expired", health.ACTION_RECONNECT))
        self.assertEqual(health.section_health(db, "7994", mycsulb_state="Connected")["state"], "Not checked yet")


class HistorySyncHelperTests(unittest.TestCase):
    def test_unsynced_and_mark(self):
        db = sqlite3.connect(":memory:")
        app.Monitor(db, app.DemoProvider())
        with db:
            db.execute("insert into history (section, at, before, after) values ('7994', '2026-12-12T21:00:00-08:00', 'Closed', 'Open')")
            db.execute("insert into history (section, at, before, after) values ('7994', '2026-12-12T21:30:00-08:00', 'Open', 'Closed')")
        rows = history.unsynced_rows(db)
        self.assertEqual(len(rows), 2)
        history.mark_synced(db, rows[0][0], "now")
        self.assertEqual([r[0] for r in history.unsynced_rows(db)], [rows[1][0]])

    def test_cloud_rows_filter_and_order(self):
        records = [{"id": 1, "class_nbr": "7994", "changed_at": "2026-12-12T10:00:00-08:00",
                    "previous_status": "Closed", "new_status": "Open"},
                   {"id": 2, "class_nbr": "7190", "changed_at": "2026-12-12T11:00:00-08:00",
                    "previous_status": "Open", "new_status": "Closed"}]
        self.assertEqual([r[0] for r in history.cloud_history_rows(records)], ["2", "1"])
        self.assertEqual([r[0] for r in history.cloud_history_rows(records, newest_first=False)], ["1", "2"])
        self.assertEqual([r[1] for r in history.cloud_history_rows(records, "7994")], ["7994"])


class DashboardLinkTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"No display for Tkinter: {error}")
        self.root.withdraw()
        self.page = [PAGE.format(seat="")]
        self.provider = CsulbScheduleProvider(lambda cn: "CECS", fetch=lambda url: self.page[0], cache_seconds=0)
        self.db = sqlite3.connect(":memory:")
        self.monitor = app.Monitor(self.db, self.provider)
        self.account = FakeAccount()
        self.dash = app.BeachWatch(self.root, self.monitor, self.provider, auth=self.account)
        self.dash.mycsulb_auth = FakeMyCSULB()
        self.dash.notify_push = self.dash.notify_email = False
        self.monitor.watch("7994")

    def tearDown(self):
        self.root.destroy()
        self.db.close()

    def test_checks_need_a_connected_mycsulb_session(self):
        self.dash.sync_mycsulb_session()
        self.assertEqual(self.provider.session, "Disconnected")
        self.dash.toggle_monitor()
        self.assertFalse(self.monitor.active)
        self.assertEqual(self.dash.section_health_info("7994")["state"], "MyCSULB not connected")

    def test_session_expiry_stops_monitoring_and_shows_reconnect(self):
        self.dash.mycsulb_auth.connected = True
        self.dash.sync_mycsulb_session()
        self.assertEqual(self.provider.session, "Connected")
        self.dash.toggle_monitor()
        self.assertTrue(self.monitor.active)
        self.dash.mycsulb_auth.connected = False  # e.g. CSULB signed the student out
        self.dash.sync_mycsulb_session()
        self.assertEqual(self.dash.mycsulb_state, "Expired")
        self.assertFalse(self.monitor.active)
        info = self.dash.section_health_info("7994")
        self.assertEqual((info["state"], info["action"]), ("Session expired", health.ACTION_RECONNECT))
        self.assertIn("MyCSULB session · Expired", self.dash.refresh_section_health())

    def test_user_disconnect_is_not_an_expiry(self):
        self.dash.mycsulb_auth.connected = True
        self.dash.sync_mycsulb_session()
        self.dash.toggle_mycsulb()  # connected -> disconnect on purpose
        self.dash.sync_mycsulb_session()
        self.assertEqual(self.dash.mycsulb_state, "Disconnected")

    def wait_for_upload(self):
        for _ in range(100):
            self.dash._drain_history_uploads()
            if not self.dash.history_upload_running:
                return
            time.sleep(0.02)

    def test_detected_change_is_saved_to_supabase_and_shown(self):
        self.dash.mycsulb_auth.connected = True
        self.dash.sync_mycsulb_session()
        self.dash.toggle_monitor()
        self.page[0] = PAGE.format(seat=DOT)
        self.dash.run_check()
        self.dash.upload_history()
        self.wait_for_upload()
        self.assertEqual([(r["class_nbr"], r["previous_status"], r["new_status"]) for r in self.account.rows],
                         [("7994", "Closed", "Open")])
        self.assertEqual(history.unsynced_rows(self.db), [])
        self.dash.cloud_history, self.dash.cloud_history_tried = None, 0.0
        self.dash.refresh_history()
        self.assertIn("Supabase", self.dash.history_status.cget("text"))
        self.assertEqual(len(self.dash.history.get_children()), 1)

    def test_upload_failure_keeps_row_queued(self):
        self.account.fail = "relation availability_history does not exist"
        with self.db:
            self.db.execute("insert into history (section, at, before, after) values ('7994', '2026-12-12T22:00:00-08:00', 'Closed', 'Open')")
        self.dash.upload_history()
        self.wait_for_upload()
        self.assertEqual(len(history.unsynced_rows(self.db)), 1)
        self.dash.cloud_history, self.dash.cloud_history_tried = None, 0.0
        self.dash.refresh_history()
        self.assertIn("this computer's copy", self.dash.history_status.cget("text"))


if __name__ == "__main__":
    unittest.main()
