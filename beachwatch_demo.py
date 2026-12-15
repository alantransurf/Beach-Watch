"""Offline BeachWatch presentation demo. Run with Python 3 and Tkinter."""

import argparse
import os
import queue
import re
import sqlite3
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

from auth_manager import AuthenticationError, MyCSULBAuth
import notifications
import availability_history as history_module
from notifications import NotificationDispatcher, alert_from_section
import monitoring_health as health_module
from monitoring_health import LookupFailed, NetworkOffline
# UC2 live checks (Samuel Garcia). SessionExpired is shared so Monitor catches both providers.
from csulb_schedule import CsulbScheduleProvider, SessionExpired, subject_from_course


@dataclass(frozen=True)
class Section:
    course: str
    title: str
    number: str
    class_number: str
    meeting: str
    initial_status: str
    professor: str = ""
    days: str = ""
    time_display: str = ""
    units: str = ""
    instruction_type: str = ""
    session_type: str = ""
    location: str = ""
    comments: str = ""
    session: str = ""
    database_id: int | None = None

    @property
    def name(self):
        return f"{self.course} · Section {self.number}"


SECTIONS = {
    section.class_number: section
    for section in (
        Section("CECS 323", "Database Fundamentals", "04", "90004", "Tue / Thu · 10:00 AM · Demo Room A", "Closed"),
        Section("CECS 323", "Database Fundamentals", "05", "90005", "Mon / Wed · 2:00 PM · Demo Room B", "Waitlist"),
        Section("CECS 328", "Algorithms", "01", "90011", "Mon / Wed · 11:00 AM · Demo Room C", "Open"),
    )
}


class DemoProvider:
    def __init__(self):
        self.session = "Disconnected"
        self.staged = {}
        # UC16 demo switches: network loss and per-section lookup failures.
        self.offline = False
        self.failing = set()

    def availability(self, section_id):
        if self.session != "Connected":
            raise SessionExpired("Demo session expired. Reconnect to resume checks.")
        if self.offline:
            raise NetworkOffline(f"{health_module.NETWORK_ERROR_PREFIX}: no internet connection. Last known results are kept.")
        if section_id in self.failing or section_id not in SECTIONS:
            raise LookupFailed(f"{health_module.LOOKUP_ERROR_PREFIX}: MyCSULB did not return this section.")
        return self.staged.get(section_id, SECTIONS[section_id].initial_status)


def make_provider():
    """UC2: live CSULB schedule by default; BEACHWATCH_DATA_SOURCE=demo keeps sample data."""
    if os.environ.get("BEACHWATCH_DATA_SOURCE", "").strip().lower() == "demo":
        return DemoProvider()
    return CsulbScheduleProvider(lambda class_number: subject_from_course(SECTIONS[class_number].course))


class Monitor:
    def __init__(self, database, provider):
        self.db = database
        self.provider = provider
        self.active = False
        self.db.executescript("""
            create table if not exists watchlist (section text primary key);
            create table if not exists checks (
                id integer primary key, section text, at text, status text, error text
            );
            create table if not exists history (
                id integer primary key, section text, at text, before text, after text
            );
            create table if not exists deliveries (
                history_id integer primary key, status text not null
            );
        """)

    def watch(self, section_id):
        with self.db:
            self.db.execute("insert or ignore into watchlist values (?)", (section_id,))

    def unwatch(self, section_id):
        with self.db:
            self.db.execute("delete from watchlist where section = ?", (section_id,))

    def replace_watchlist(self, section_ids):
        with self.db:
            self.db.execute("delete from watchlist")
            self.db.executemany(
                "insert or ignore into watchlist (section) values (?)",
                [(section_id,) for section_id in section_ids],
            )

    def watched(self):
        return [row[0] for row in self.db.execute("select section from watchlist order by section")]

    def latest(self, section_id):
        return self.db.execute(
            "select status from checks where section = ? and error is null order by id desc limit 1",
            (section_id,),
        ).fetchone()

    def check(self):
        for section_id in self.watched():
            at = datetime.now().astimezone().isoformat(timespec="seconds")
            try:
                status = self.provider.availability(section_id)
            except SessionExpired as error:
                with self.db:
                    self.db.execute(
                        "insert into checks (section, at, error) values (?, ?, ?)",
                        (section_id, at, str(error)),
                    )
                self.active = False
                return
            except NetworkOffline as error:
                # UC16: record the outage but keep monitoring on and keep last known results.
                with self.db:
                    self.db.execute(
                        "insert into checks (section, at, error) values (?, ?, ?)",
                        (section_id, at, str(error)),
                    )
                return
            except LookupFailed as error:
                # UC16: flag only this section; never guess its status.
                with self.db:
                    self.db.execute(
                        "insert into checks (section, at, error) values (?, ?, ?)",
                        (section_id, at, str(error)),
                    )
                continue
            except Exception as error:
                # UC2: a failed lookup (unreachable page, section not found) is recorded
                # as a failed check and retried next time. It is never a status change.
                with self.db:
                    self.db.execute(
                        "insert into checks (section, at, error) values (?, ?, ?)",
                        (section_id, at, str(error) or type(error).__name__),
                    )
                continue

            with self.db:
                self.db.execute(
                    "insert into checks (section, at, status) values (?, ?, ?)",
                    (section_id, at, status),
                )
                previous = self.db.execute(
                    "select status from checks where section = ? and error is null order by id desc limit 1 offset 1",
                    (section_id,),
                ).fetchone()
                if previous and previous[0] != status:
                    event = self.db.execute(
                        "insert into history (section, at, before, after) values (?, ?, ?, ?)",
                        (section_id, at, previous[0], status),
                    )
                    self.db.execute("insert into deliveries values (?, 'Pending')", (event.lastrowid,))

    def pending(self):
        return self.db.execute("""
            select history.id, section, before, after from history
            join deliveries on history_id = history.id where status = 'Pending' order by history.id
        """).fetchall()

    def mark_delivery(self, event_id, state):
        with self.db:
            self.db.execute("update deliveries set status = ? where history_id = ?", (state, event_id))

    def reset(self):
        with self.db:
            for table in ("watchlist", "checks", "history", "deliveries"):
                self.db.execute(f"delete from {table}")
        self.active = False


def local_time_text(value):
    """Show a Supabase UTC timestamp in this computer's local time (Sena Matsuzoe)."""
    if not value:
        return ""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().strftime("%b %d, %I:%M:%S %p")
    except ValueError:
        return str(value)[:19].replace("T", " ")


def display_time(value):
    return datetime.fromisoformat(value).strftime("%b %d, %I:%M:%S %p")


class BeachWatch:
    def __init__(self, root, monitor, provider, auth=None, account_root=None, preferences=None):
        self.root = root
        self.monitor = monitor
        self.provider = provider
        self.auth = auth
        self.account_root = account_root
        # Keep one UC1 browser owner alive for as long as the dashboard is open.
        self.mycsulb_auth = MyCSULBAuth()
        self.mycsulb_login_pending = False
        self.resume_after_login = False
        self.login_window_hidden = False
        # UC16 <- UC1: with live checks, the check session follows the real MyCSULB session.
        self.session_linked = isinstance(provider, CsulbScheduleProvider)
        self.mycsulb_was_connected = False
        self.mycsulb_state = health_module.MYCSULB_DISCONNECTED
        if self.session_linked:
            self.provider.session = "Disconnected"
        # UC4: Supabase is the history record; the local table is the upload queue.
        self.cloud_history = None
        self.cloud_history_error = None
        self.cloud_history_tried = 0.0
        self.history_uploads = queue.Queue()
        self.history_upload_running = False
        self.catalog_error = None
        if self.auth:
            try:
                catalog_rows = self.auth.get_course_catalog(semester_id=1)
                loaded_sections = {}
                for row in catalog_rows:
                    class_number = str(row.get("class_nbr") or "").strip()
                    if not class_number:
                        continue
                    subject = str(row.get("subject") or "").strip()
                    catalog_number = str(row.get("catalog_nbr") or "").strip()
                    course_code = " ".join(part for part in (subject, catalog_number) if part)
                    loaded_sections[class_number] = Section(
                        course=course_code,
                        title=str(row.get("title") or ""),
                        number=str(row.get("section_nbr") or ""),
                        class_number=class_number,
                        meeting=str(row.get("time_display") or ""),
                        initial_status=str(row.get("status") or "Unknown"),
                        professor=str(row.get("instructor_name") or ""),
                        days=str(row.get("days") or ""),
                        time_display=str(row.get("time_display") or ""),
                        units=str(row.get("units") or ""),
                        instruction_type=str(row.get("instruction_type") or ""),
                        session_type=str(row.get("session_type") or ""),
                        location=str(row.get("location") or ""),
                        comments=str(row.get("comments") or ""),
                        session=str(row.get("session") or ""),
                        database_id=int(row["id"]) if row.get("id") is not None else None,
                    )
                SECTIONS.clear()
                SECTIONS.update(loaded_sections)
                if not loaded_sections:
                    self.catalog_error = "Supabase returned no Spring 2027 course sections."
            except Exception as error:
                SECTIONS.clear()
                self.catalog_error = f"Could not load the Supabase course catalog: {error}"
        else:
            SECTIONS.clear()
            self.catalog_error = "Sign in to BeachWatch to load the Supabase course catalog."
        self.preferences = {
            "monitoring_enabled": False,
            "check_interval_seconds": 30,
            "notify_in_app": True,
            "notify_email": False,
        }
        if preferences:
            self.preferences.update(preferences)
        self.preferences["monitoring_enabled"] = self.preferences.get("monitoring_enabled") is True
        self.preferences["check_interval_seconds"] = int(self.preferences.get("check_interval_seconds") or 30)
        self.preferences["notify_in_app"] = self.preferences.get("notify_in_app") is True
        self.preferences["notify_email"] = self.preferences.get("notify_email") is True
        self.notify_in_app = self.preferences["notify_in_app"]
        self.notify_email = self.preferences["notify_email"]
        # UC5 alarm/push switches are device settings saved on this computer.
        # UC5: the alert email address saved in the BeachWatch account.
        self.alert_email = ""
        if auth and hasattr(auth, "get_notification_email"):
            try:
                self.alert_email = auth.get_notification_email()
            except Exception:
                self.alert_email = ""
        # UC5: this account's own ntfy topic (created once, saved to the account).
        self.push_topic = ""
        if auth and hasattr(auth, "ensure_push_topic"):
            try:
                self.push_topic = auth.ensure_push_topic()
            except Exception:
                self.push_topic = ""
                self._topic_error = True
        local_channels = notifications.load_local_channel_settings()
        self.notify_alarm = local_channels["notify_alarm"]
        self.notify_push = local_channels["notify_push"]
        self.selected = None
        self.popups = []
        # UC5 (Sena Matsuzoe): desktop + email alert channels and their results.
        self.notifier = NotificationDispatcher()
        self.delivery_results = queue.Queue()
        self.test_alerts = []
        root.title("BeachWatch")
        root.geometry("970x680")
        root.minsize(780, 590)
        root.configure(background="#f6f3ec")

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TButton", padding=(10, 7))
        style.configure("TNotebook.Tab", padding=(15, 9))
        style.configure("Treeview", rowheight=31)
        style.configure("Treeview.Heading", padding=(8, 6))
        style.configure("Title.TLabel", font=("Arial", 17, "bold"))
        style.configure("Status.TLabel", font=("Arial", 11), padding=(0, 3))

        header = tk.Frame(root, bg="#182922", padx=24, pady=16)
        header.pack(fill="x")
        tk.Label(header, text="BeachWatch", font=("Arial", 24, "bold"), bg="#182922", fg="#fffaf0").pack(side="left")
        tk.Label(header, text="SPRING 2027 · SUPABASE CATALOG", font=("Arial", 10, "bold"),
                 bg="#f2d184", fg="#182922", padx=12, pady=6).pack(side="right")

        controls = ttk.Frame(root, padding=(20, 12))
        controls.pack(fill="x")
        self.session = ttk.Label(controls, style="Status.TLabel")
        self.session.pack(side="left")
        self.account = ttk.Button(controls, text="Connect to MyCSULB", command=self.toggle_mycsulb)
        self.account.pack(side="left", padx=12)
        if self.auth and self.auth.user:
            user_email = self.auth.user.get("email", "")
            ttk.Label(controls, text=f"Signed in: {user_email}").pack(side="left", padx=(8, 0))
            ttk.Button(controls, text="Sign out", command=self.sign_out).pack(side="right", padx=(8, 0))
        ttk.Button(controls, text="Reset demo", command=self.reset).pack(side="right")

        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=20, pady=(0, 12))
        startup_text = (
            "Account preferences loaded: "
            f"Monitoring {'ON' if self.preferences['monitoring_enabled'] else 'OFF'} · "
            f"Interval {self.preferences['check_interval_seconds']}s · "
            f"In-app {'ON' if self.preferences['notify_in_app'] else 'OFF'} · "
            f"Email {'ON' if self.preferences['notify_email'] else 'OFF'}"
        )
        self.notice = ttk.Label(root, text=startup_text, padding=(22, 0, 22, 12))
        self.notice.pack(fill="x")
        catalog = self.tab("Class Search", "Find a class")
        search = ttk.Frame(catalog)
        search.pack(fill="x", pady=(0, 12))

        search_by_row = ttk.Frame(search)
        search_by_row.pack(fill="x", pady=(0, 6))
        ttk.Label(search_by_row, text="Search By").pack(side="left", padx=(0, 10))
        self.search_by = tk.StringVar(value="Course")
        self.search_by_dropdown = ttk.Combobox(
            search_by_row,
            textvariable=self.search_by,
            values=("Course", "Course Number", "Title", "Professor"),
            state="readonly",
            width=24,
        )
        self.search_by_dropdown.pack(side="left")
        self.search_by_dropdown.bind("<<ComboboxSelected>>", self.on_search_field_changed)

        search_input_row = ttk.Frame(search)
        search_input_row.pack(fill="x")
        self.query = tk.StringVar()
        self.search_entry = ttk.Entry(search_input_row, textvariable=self.query, width=34)
        self.search_entry.pack(side="left")
        self.search_entry.bind("<Return>", self.search)
        ttk.Button(
            search_input_row, text="Search", command=self.apply_search
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            search_input_row, text="Reset", command=self.reset_search
        ).pack(side="left", padx=(8, 0))
        self.search_results_label = ttk.Label(search, text="")
        self.search_results_label.pack(anchor="w", pady=(4, 0))
        self.search_results_label.bind("<Configure>", lambda _event: None)
        self.search_entry.bind("<Return>", lambda _event: self.apply_search())
        catalog_columns = (
            "Course Number", "Course", "Title", "Section Number",
            "Professor", "Days", "Times", "Availability"
        )
        # Pack the details panel at the bottom first so the expanding course
        # table cannot push it below the visible window.
        details_panel = ttk.LabelFrame(catalog, text="Selected class details", padding=(10, 7))
        details_panel.pack(side="bottom", fill="x", pady=(10, 6))
        self.details = ttk.Label(
            details_panel,
            text="Select a course above to view its additional information.",
            justify="left", anchor="w"
        )
        self.details.pack(fill="x", anchor="w")
        self.add = ttk.Button(
            details_panel, text="Add section to watchlist",
            state="disabled", command=self.add_watch
        )
        self.add.pack(anchor="w", pady=(7, 0))

        self.catalog = self.table(
            catalog, catalog_columns,
            (105, 155, 230, 100, 150, 90, 150, 125)
        )
        self.catalog.bind("<<TreeviewSelect>>", self.select_class)
        if self.catalog_error:
            self.notice.config(text=self.catalog_error)

        watch = self.tab("Watchlist", "Watched sections")
        self.watch = self.table(watch, ("Course / section", "Last known status", "Monitoring"), (260, 180, 180))
        actions = ttk.Frame(watch)
        actions.pack(fill="x", pady=(12, 0))
        self.monitor_button = ttk.Button(actions, command=self.toggle_monitor)
        self.monitor_button.pack(side="left")
        ttk.Button(actions, text="Stage status change", command=self.stage_opening).pack(side="left", padx=8)
        # UC4: shortcut from a watched section to its history.
        ttk.Button(actions, text="View history", command=self.view_history).pack(side="right", padx=8)
        ttk.Button(actions, text="Remove selected", command=self.remove_watch).pack(side="right")
        # Shared by UC4/UC16: sample-data check session until live MyCSULB lookups (UC2) exist.
        self.sample_session_button = ttk.Button(actions, command=self.toggle_sample_session)
        if not isinstance(provider, CsulbScheduleProvider):
            self.sample_session_button.pack(side="left")
        live = isinstance(self.provider, CsulbScheduleProvider)
        ttk.Label(watch, text=(
            "Checks read the live CSULB Schedule of Classes (UC2) while your MyCSULB session is connected: "
            "a green 'Seats available' dot is Open, a blank cell is Closed. Connect MyCSULB, then start "
            "monitoring to check watched sections automatically."
        ) if live else (
            "Checks use sample data. Connect the sample data session, start monitoring, then stage a status "
            "change to see it on the next check."
        ), wraplength=650, padding=(0, 12)).pack(anchor="w")

        history = self.tab("History", "Availability changes")
        history_controls = ttk.Frame(history)
        history_controls.pack(fill="x", pady=(0, 12))
        ttk.Label(history_controls, text="Section").pack(side="left", padx=(0, 10))
        # UC4: filter by watched section, choose the order, explain empty/error states.
        self.history_keys = [""]
        self.history_filter = ttk.Combobox(history_controls, state="readonly", width=34,
                                           values=["All sections"])
        self.history_filter.current(0)
        self.history_filter.pack(side="left")
        self.history_filter.bind("<<ComboboxSelected>>", lambda event: self.refresh())
        ttk.Label(history_controls, text="Order").pack(side="left", padx=(16, 8))
        self.history_order = ttk.Combobox(history_controls, state="readonly", width=14,
                                          values=["Newest first", "Oldest first"])
        self.history_order.current(0)
        self.history_order.pack(side="left")
        self.history_order.bind("<<ComboboxSelected>>", lambda event: self.refresh())
        self.tabs.bind("<<NotebookTabChanged>>", self._on_tab_changed, add="+")
        self.history_status = ttk.Label(history, text="", padding=(0, 0, 0, 8))
        self.history_status.pack(anchor="w")
        self.history = self.table(history, ("When", "Section", "Previous", "New"), (175, 260, 110, 110))

        health = self.tab("System Health", "Monitoring health")
        self.health = ttk.Label(health, style="Status.TLabel", justify="left")
        self.health.pack(anchor="w")
        # UC16: per-section health, stale/failed results and recovery actions.
        self.connectivity = health_module.ConnectivityMonitor()
        self.connectivity.check_async()
        recovery = ttk.Frame(health)
        recovery.pack(fill="x", pady=(6, 4))
        ttk.Button(recovery, text="Do recovery action", command=self.do_recovery_action).pack(side="left")
        ttk.Button(recovery, text="Run check now", command=self.run_check_now).pack(side="left", padx=(8, 0))
        self.network_button = ttk.Button(recovery, text="Simulate network loss", command=self.toggle_network_loss)
        self.network_button.pack(side="left", padx=(8, 0))
        ttk.Button(recovery, text="Simulate lookup failure", command=self.toggle_lookup_failure
                   ).pack(side="left", padx=(8, 0))
        self.section_health = self.table(
            health, ("Section", "Observed status", "Last successful check", "State", "Recovery action"),
            (215, 115, 170, 120, 160))
        self.section_health.configure(height=3)
        self.section_health.master.pack_configure(expand=False, fill="x")  # keep prefs visible
        self.section_health.bind("<Double-1>", lambda _event: self.do_recovery_action())
        prefs = ttk.LabelFrame(health, text="Account monitoring preferences", padding=10)
        prefs.pack(fill="x", pady=(10, 10))
        self.monitoring_pref_var = tk.BooleanVar(value=bool(self.preferences["monitoring_enabled"]))
        self.notify_app_var = tk.BooleanVar(value=self.notify_in_app)
        self.notify_email_var = tk.BooleanVar(value=self.notify_email)
        self.interval_var = tk.StringVar(value=str(self.preferences["check_interval_seconds"]))
        self.monitoring_pref_check = ttk.Checkbutton(
            prefs, text="Monitoring enabled for this account",
            variable=self.monitoring_pref_var
        )
        self.monitoring_pref_check.grid(row=0, column=0, sticky="w", padx=4, pady=3)
        ttk.Label(prefs, text="Check interval (seconds; minimum 30)").grid(row=1, column=0, sticky="w", padx=4)
        self.interval_spinbox = ttk.Spinbox(
            prefs, from_=30, to=86400, increment=30, width=10,
            textvariable=self.interval_var
        )
        self.interval_spinbox.grid(row=1, column=1, sticky="w", padx=4)
        self.notify_app_check = ttk.Checkbutton(
            prefs, text="Desktop notifications (Windows toast + in-app popup)",
            variable=self.notify_app_var
        )
        self.notify_app_check.grid(row=2, column=0, sticky="w", padx=4)
        self.notify_email_check = ttk.Checkbutton(
            prefs, text="Email notifications (sent to your account email)",
            variable=self.notify_email_var
        )
        self.notify_email_check.grid(row=3, column=0, sticky="w", padx=4)
        self.notify_alarm_var = tk.BooleanVar(master=self.root, value=self.notify_alarm)
        self.notify_push_var = tk.BooleanVar(master=self.root, value=self.notify_push)
        self.notify_alarm_check = ttk.Checkbutton(
            prefs, text="Persistent audible alarm (rings until you press Stop alarm)",
            variable=self.notify_alarm_var
        )
        self.notify_alarm_check.grid(row=4, column=0, sticky="w", padx=4)
        self.notify_push_check = ttk.Checkbutton(
            prefs, text="Mobile push notifications (free ntfy app on your phone)",
            variable=self.notify_push_var
        )
        self.notify_push_check.grid(row=5, column=0, sticky="w", padx=4)
        ttk.Label(prefs, text="Alarm and push switches are saved on this computer."
                  ).grid(row=6, column=0, sticky="w", padx=4, pady=(2, 0))
        email_row = ttk.Frame(prefs)
        email_row.grid(row=7, column=0, columnspan=2, sticky="w", padx=4, pady=(8, 0))
        ttk.Label(email_row, text="Send email alerts to").pack(side="left")
        self.alert_email_var = tk.StringVar(master=self.root, value=self.alert_email)
        self.alert_email_entry = ttk.Entry(email_row, width=34, textvariable=self.alert_email_var)
        self.alert_email_entry.pack(side="left", padx=6)
        ttk.Label(email_row, text="(blank = your account email; saved to your BeachWatch account)"
                  ).pack(side="left")
        topic_row = ttk.Frame(prefs)
        topic_row.grid(row=8, column=0, columnspan=2, sticky="w", padx=4, pady=(8, 0))
        ttk.Label(topic_row, text="Your phone push topic").pack(side="left")
        self.push_topic_var = tk.StringVar(
            master=self.root, value=self.push_topic or ("Could not load - press New topic" if getattr(self, "_topic_error", False)
                                      else "Sign in to get a topic"))
        ttk.Entry(topic_row, width=34, textvariable=self.push_topic_var,
                  state="readonly").pack(side="left", padx=6)
        ttk.Button(topic_row, text="Copy", command=self.copy_push_topic).pack(side="left")
        ttk.Button(topic_row, text="New topic", command=self.new_push_topic).pack(side="left", padx=(6, 0))
        ttk.Label(prefs, text="In the ntfy app tap +, paste this topic and subscribe. "
                              "It is private to your account; don't share it."
                  ).grid(row=9, column=0, columnspan=2, sticky="w", padx=4, pady=(2, 0))

        # Explicitly hydrate the visible controls from the normalized account
        # preferences. Clear ttk's alternate state to avoid ambiguous blue boxes.
        self._apply_preferences_to_widgets()
        ttk.Button(prefs, text="Save preferences", command=self.save_preferences).grid(row=0, column=1, padx=4)
        self.expire = ttk.Button(health, text="Simulate session expiry", command=self.expire_session)
        self.expire.pack(anchor="w", pady=(4, 12))
        self.checks = self.table(health, ("When", "Section", "Result"), (160, 185, 355))

        alerts = self.tab("Notifications", "Alert deliveries (desktop, alarm, email, push)")
        alert_actions = ttk.Frame(alerts)
        alert_actions.pack(fill="x", pady=(0, 8))
        ttk.Button(
            alert_actions, text="Send test alert for selected watched section",
            command=self.send_test_alert,
        ).pack(side="left")
        self.stop_alarm_button = ttk.Button(alert_actions, text="Stop alarm",
                                            command=self.stop_alarm, state="disabled")
        self.stop_alarm_button.pack(side="left", padx=(8, 0))
        self.channel_label = ttk.Label(alert_actions, text="")
        self.channel_label.pack(side="left", padx=12)
        self.deliveries = self.table(alerts, ("When", "Section", "Change", "Delivery"), (170, 205, 180, 260))
        self.cloud_notifications = self.table(alerts, ("Saved at", "Notification", "Message"), (170, 250, 350))
        ttk.Label(alerts, text="Account notification history (synced from Supabase)",
                  padding=(0, 10, 0, 4)).pack(anchor="w")
        self.search()
        self.refresh()
        self.root.after(400, self.poll_deliveries)
        self.root.after(300, self.restore_mycsulb)
        interval_ms = int(self.preferences.get("check_interval_seconds", 30)) * 1000
        self.root.after(max(1000, interval_ms), self.tick)

    def tab(self, label, heading):
        panel = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(panel, text=label)
        ttk.Label(panel, text=heading, style="Title.TLabel").pack(anchor="w", pady=(0, 12))
        return panel

    @staticmethod
    def table(panel, labels, widths):
        region = ttk.Frame(panel)
        region.pack(fill="both", expand=True)
        table = ttk.Treeview(region, columns=labels, show="headings", selectmode="browse", height=6)
        scroll = ttk.Scrollbar(region, orient="vertical", command=table.yview)
        xscroll = ttk.Scrollbar(region, orient="horizontal", command=table.xview)
        table.configure(yscrollcommand=scroll.set, xscrollcommand=xscroll.set)
        scroll.pack(side="right", fill="y")
        xscroll.pack(side="bottom", fill="x")
        table.pack(side="left", fill="both", expand=True)
        for label, width in zip(labels, widths):
            table.heading(label, text=label)
            table.column(label, width=width, minwidth=70)
        return table

    @staticmethod
    def fill(table, rows):
        selected = table.selection()
        table.delete(*table.get_children())
        for key, values in rows:
            table.insert("", "end", iid=key, values=values)
        if selected and table.exists(selected[0]):
            table.selection_set(selected[0])

    def status(self, section_id):
        last = self.monitor.latest(section_id)
        return last[0] if last else SECTIONS[section_id].initial_status

    def on_search_field_changed(self, _event=None):
        """Synchronize the selected dropdown value with the search field variable."""
        self.search_by.set(self.search_by_dropdown.get().strip())

    def apply_search(self):
        """Filter the catalog using the current dropdown selection and entry text."""
        query = " ".join(str(self.search_entry.get()).casefold().split())
        # Read the visible dropdown value at click time, not a cached default.
        search_field = self.search_by_dropdown.get().strip()
        field_values = {
            "Course": lambda section, key: section.course,
            "Course Number": lambda section, key: key,
            "Title": lambda section, key: section.title,
            "Professor": lambda section, key: section.professor,
        }
        getter = field_values.get(search_field)

        rows = []
        for key, section in SECTIONS.items():
            searchable = getter(section, key) if getter else ""
            searchable = " ".join(str(searchable or "").casefold().split())
            # Case-insensitive substring matching: 6061 matches class number 6061.
            if not query or query in searchable:
                rows.append((key, (
                    section.class_number,
                    section.course,
                    section.title,
                    section.number,
                    section.professor,
                    section.days,
                    section.time_display,
                    self.status(key),
                )))

        self.fill(self.catalog, rows)
        self.selected = None
        self.details.config(text="Select a course above to view its additional information.")
        self.add.config(state="disabled")
        self.search_results_label.config(
            text=f"Search By {search_field}: Showing {len(rows):,} of {len(SECTIONS):,} course sections"
        )
        self.catalog.update_idletasks()

    def reset_search(self):
        """Clear the search and restore the complete course catalog."""
        self.search_entry.delete(0, "end")
        self.query.set("")
        self.apply_search()

    def search(self, *_):
        # Retain compatibility with existing refresh/startup calls.
        self.apply_search()

    def select_class(self, _event=None):
        selected = self.catalog.selection()
        self.selected = selected[0] if selected else None
        if self.selected is None:
            self.details.config(text="Select a course above to view its additional information.")
            self.add.config(state="disabled")
            return
        section = SECTIONS[self.selected]
        instruction_session = " - ".join(
            value for value in (section.instruction_type, section.session_type) if value
        ) or "Not provided"
        session_display = section.session or "Not provided"
        if session_display == "Spring":
            session_display = "Spring 2027"
        detail_text = (
            f"Units: {section.units or 'Not provided'}\n"
            f"{instruction_session}\n"
            f"Location: {section.location or 'Not provided'}\n"
            f"Comments: {section.comments or 'None'}\n"
            f"{session_display}"
        )
        self.details.config(text=detail_text)
        self.add.config(state="disabled" if self.selected in self.monitor.watched() else "normal")

    def add_watch(self):
        if self.selected:
            if self.auth:
                try:
                    self.auth.add_watchlist_section(SECTIONS[self.selected])
                except Exception as error:
                    messagebox.showerror(
                        "Could not save watchlist",
                        f"BeachWatch could not save this section to Supabase.\n\n{error}",
                        parent=self.root,
                    )
                    return
            self.monitor.watch(self.selected)
            self.notice.config(text=f"Watching {SECTIONS[self.selected].name}. Saved to your account.")
            self.refresh()
            self.tabs.select(1)

    def remove_watch(self):
        selected = self.watch.selection()
        if selected:
            if self.auth:
                try:
                    self.auth.remove_watchlist_section(SECTIONS[selected[0]].class_number)
                except Exception as error:
                    messagebox.showerror(
                        "Could not remove watchlist entry",
                        f"BeachWatch could not remove this section from Supabase.\n\n{error}",
                        parent=self.root,
                    )
                    return
            self.monitor.unwatch(selected[0])
            if not self.monitor.watched():
                self.monitor.active = False
            self.notice.config(text="Section removed from your account watchlist.")
            self.refresh()

    def _apply_preferences_to_widgets(self):
        values = {
            "monitoring_enabled": self.preferences["monitoring_enabled"],
            "check_interval_seconds": self.preferences["check_interval_seconds"],
            "notify_in_app": self.preferences["notify_in_app"],
            "notify_email": self.preferences["notify_email"],
        }
        self.monitoring_pref_var.set(values["monitoring_enabled"])
        self.notify_app_var.set(values["notify_in_app"])
        self.notify_email_var.set(values["notify_email"])
        self.notify_alarm_var.set(self.notify_alarm)
        self.notify_push_var.set(self.notify_push)
        self.interval_var.set(str(values["check_interval_seconds"]))

        for widget, enabled in (
            (self.monitoring_pref_check, values["monitoring_enabled"]),
            (self.notify_app_check, values["notify_in_app"]),
            (self.notify_email_check, values["notify_email"]),
            (self.notify_alarm_check, self.notify_alarm),
            (self.notify_push_check, self.notify_push),
        ):
            widget.state(["!alternate"])
            widget.state(["selected"] if enabled else ["!selected"])

        # Force the spinbox display to refresh from the saved interval.
        self.interval_spinbox.delete(0, "end")
        self.interval_spinbox.insert(0, str(values["check_interval_seconds"]))

    def save_local_channels(self):
        """Save the UC5 alarm/push switches on this computer (Sena Matsuzoe)."""
        saved = notifications.save_local_channel_settings({
            "notify_alarm": self.notify_alarm_check.instate(["selected"]),
            "notify_push": self.notify_push_check.instate(["selected"]),
        })
        self.notify_alarm = saved["notify_alarm"]
        self.notify_push = saved["notify_push"]
        if not self.notify_alarm:
            self.stop_alarm()
        return saved

    def save_alert_email(self):
        """Save the alert address to the BeachWatch account if it changed (UC5)."""
        wanted = self.alert_email_entry.get().strip()
        if wanted == self.alert_email:
            return self.alert_email
        if not self.auth or not hasattr(self.auth, "save_notification_email"):
            raise RuntimeError("Sign in to save an alert email address.")
        self.alert_email = self.auth.save_notification_email(wanted)
        self.alert_email_var.set(self.alert_email)
        return self.alert_email

    def save_preferences(self):
        # Email first: a typo stops the save before anything else changes.
        try:
            self.save_alert_email()
        except Exception as error:
            messagebox.showerror("Could not save alert email", str(error), parent=self.root)
            return
        try:
            self.save_local_channels()
        except OSError as error:
            messagebox.showerror("Could not save alarm/push settings", str(error), parent=self.root)
            return
        # Read the live widget state/value directly, rather than trusting
        # potentially stale Tk variables.
        raw_values = {
            "monitoring_widget_selected": self.monitoring_pref_check.instate(["selected"]),
            "interval_widget_text": self.interval_spinbox.get().strip(),
            "notify_app_widget_selected": self.notify_app_check.instate(["selected"]),
            "notify_email_widget_selected": self.notify_email_check.instate(["selected"]),
            "monitoring_variable": repr(self.monitoring_pref_var.get()),
            "interval_variable": repr(self.interval_var.get()),
            "notify_app_variable": repr(self.notify_app_var.get()),
            "notify_email_variable": repr(self.notify_email_var.get()),
        }
        try:
            interval_text = raw_values["interval_widget_text"]
            interval = int(interval_text)
            if interval < 30 or interval > 86400:
                raise ValueError("Check interval must be between 30 and 86400 seconds.")

            prefs = {
                "monitoring_enabled": bool(raw_values["monitoring_widget_selected"]),
                "check_interval_seconds": interval,
                "notify_in_app": bool(raw_values["notify_app_widget_selected"]),
                "notify_email": bool(raw_values["notify_email_widget_selected"]),
            }
            if not self.auth:
                raise RuntimeError("No signed-in Supabase account is attached to this dashboard.")

            saved = self.auth.save_monitoring_preferences(**prefs)
            verified = {key: saved.get(key) for key in prefs}
            if verified != prefs:
                raise RuntimeError(
                    f"Verification mismatch. Widget values sent: {prefs}; Supabase values: {verified}"
                )

            self.preferences.update(saved)
            self.notify_in_app = bool(saved["notify_in_app"])
            self.notify_email = bool(saved["notify_email"])
            self.monitor.active = bool(saved["monitoring_enabled"]) and self.provider.session == "Connected"

            self._apply_preferences_to_widgets()

            diagnostic = (
                "Live values read directly from the widgets:\n"
                f"  Monitoring selected: {raw_values['monitoring_widget_selected']}\n"
                f"  Interval shown: {raw_values['interval_widget_text']} seconds\n"
                f"  In-app selected: {raw_values['notify_app_widget_selected']}\n"
                f"  Email selected: {raw_values['notify_email_widget_selected']}\n\n"
                "Tk variable values (for comparison):\n"
                f"  Monitoring variable: {raw_values['monitoring_variable']}\n"
                f"  Interval variable: {raw_values['interval_variable']}\n"
                f"  In-app variable: {raw_values['notify_app_variable']}\n"
                f"  Email variable: {raw_values['notify_email_variable']}\n\n"
                "Values sent to Supabase:\n"
                f"  Monitoring: {prefs['monitoring_enabled']}\n"
                f"  Check interval: {prefs['check_interval_seconds']} seconds\n"
                f"  In-app notifications: {prefs['notify_in_app']}\n"
                f"  Email preference: {prefs['notify_email']}\n\n"
                "Values read back and verified from Supabase:\n"
                f"  Monitoring: {verified['monitoring_enabled']}\n"
                f"  Check interval: {verified['check_interval_seconds']} seconds\n"
                f"  In-app notifications: {verified['notify_in_app']}\n"
                f"  Email preference: {verified['notify_email']}"
            )
            self.notice.config(text="Preferences saved and verified in your BeachWatch account.")
            messagebox.showinfo(
                "Preferences saved — widget-state verification",
                diagnostic,
                parent=self.root,
            )
            self.refresh()
        except ValueError as error:
            messagebox.showerror("Invalid preferences", str(error), parent=self.root)
        except Exception as error:
            messagebox.showerror(
                "Could not verify preferences",
                "BeachWatch could not confirm the settings you selected.\n\n"
                f"Live widget values:\n"
                f"  Monitoring selected: {raw_values['monitoring_widget_selected']}\n"
                f"  Interval shown: {raw_values['interval_widget_text']}\n"
                f"  In-app selected: {raw_values['notify_app_widget_selected']}\n"
                f"  Email selected: {raw_values['notify_email_widget_selected']}\n\n"
                f"Tk variable values:\n"
                f"  Monitoring: {raw_values['monitoring_variable']}\n"
                f"  Interval: {raw_values['interval_variable']}\n"
                f"  In-app: {raw_values['notify_app_variable']}\n"
                f"  Email: {raw_values['notify_email_variable']}\n\n"
                f"Details: {error}",
                parent=self.root,
            )

    def sign_out(self):
        if not messagebox.askyesno("Sign out", "Sign out of BeachWatch?", parent=self.root):
            return
        self.notifier.alarm.shutdown()
        self.mycsulb_auth.close(forget=True)
        if self.auth:
            self.auth.sign_out()
        self.root.destroy()
        if self.account_root and self.account_root.winfo_exists():
            self.account_root.deiconify()
            self.account_root.update_idletasks()
            # Rebuild the account screen in its signed-out state.
            callback = getattr(self.account_root, "_beachwatch_show_login", None)
            if callback:
                callback()

    def toggle_mycsulb(self):
        """Connect: open the CSULB login, which finishes by itself. Disconnect or cancel otherwise."""
        if self.mycsulb_auth.is_connected():
            self.mycsulb_auth.close(forget=True)
            self.mycsulb_login_pending = False
            self.mycsulb_was_connected = False  # the user disconnected on purpose; not an expiry
            self.notice.config(text="MyCSULB disconnected. The saved session was removed from this computer.")
            self.refresh()
            return

        if self.mycsulb_login_pending and self.mycsulb_auth.context is not None:
            self.cancel_mycsulb_login("MyCSULB login cancelled.")
            return

        if self.mycsulb_auth.context is not None:
            # A background session that expired: start over with a fresh login.
            self.mycsulb_auth.close(forget=True)

        try:
            self.mycsulb_auth.open_for_login()
            self.mycsulb_login_pending = True
            self.notice.config(
                text="Sign in with your CSULB/Microsoft account in the Chromium window. BeachWatch "
                     "connects by itself as soon as the Enrollment Cart opens."
            )
            self.login_window_hidden = False
            self.root.after(750, self.poll_mycsulb_login)
        except Exception as error:
            self.mycsulb_login_pending = False
            self.mycsulb_auth.close()
            self.notice.config(text=f"Could not open MyCSULB ({type(error).__name__}): {error}")
            messagebox.showerror(
                "MyCSULB connection error",
                f"{type(error).__name__}: {error}",
                parent=self.root,
            )
        self.refresh()

    def cancel_mycsulb_login(self, message):
        self.mycsulb_auth.close()
        self.mycsulb_login_pending = False
        self.resume_after_login = False
        self.notice.config(text=message)
        self.refresh()

    def poll_mycsulb_login(self):
        """UC1: watch the login window and finish the connection once the Enrollment Cart opens."""
        if not self.mycsulb_login_pending or self.mycsulb_auth.context is None:
            return
        started = time.monotonic()
        state = self.mycsulb_auth.login_progress()
        trace = (state, tuple(getattr(self.mycsulb_auth, "login_urls", ()) or ()))
        if trace != getattr(self, "_login_trace", None):
            self._login_trace = trace
            print(f"[MyCSULB login] {datetime.now().strftime('%H:%M:%S.%f')[:-3]} {state} "
                  f"(check {time.monotonic() - started:.2f}s) {' | '.join(trace[1])}", flush=True)
        if state == "closed":
            self.cancel_mycsulb_login("The MyCSULB login window was closed before sign-in finished. "
                                      "Click Connect to MyCSULB to try again.")
            return
        if state == "loading" and not self.login_window_hidden:
            # Sign-in is done: get the window out of the way while the cart finishes loading.
            self.login_window_hidden = bool(self.mycsulb_auth.hide_window())
            self.notice.config(text="Signed in to MyCSULB. Finishing the connection…")
        if state != "ready":
            self.root.after(750, self.poll_mycsulb_login)
            return
        try:
            began = time.monotonic()
            self.mycsulb_auth.run_in_background()
            print(f"[MyCSULB login] {datetime.now().strftime('%H:%M:%S.%f')[:-3]} background session ready "
                  f"in {time.monotonic() - began:.2f}s", flush=True)
            self.mycsulb_login_pending = False
            self.notice.config(
                text="MyCSULB connected. The login window closed and the session runs in the "
                     "background, so it also reconnects the next time you open BeachWatch."
            )
            self.sync_mycsulb_session()
            if self.resume_after_login and self.monitor.watched() and self.provider.session == "Connected":
                self.monitor.active = True
                self.run_check()
                self.notice.config(text="MyCSULB reconnected. Monitoring resumed and a check ran.")
            self.resume_after_login = False
        except Exception as error:
            self.mycsulb_login_pending = False
            self.mycsulb_auth.close()
            self.notice.config(text=f"MyCSULB connection error: {error}")
            messagebox.showwarning("MyCSULB not ready", str(error), parent=self.root)
        self.refresh()

    def toggle_monitor(self):
        if self.monitor.active:
            self.monitor.active = False
            self.notice.config(text="Monitoring stopped.")
        elif self.provider.session != "Connected" or not self.monitor.watched():
            self.notice.config(text=(
                "Connect MyCSULB and add a section before starting monitoring." if self.session_linked
                else "Connect the check session and add a section before starting monitoring."))
        else:
            self.monitor.active = True
            self.notice.config(text="Monitoring started. Stage a seat opening to see an alert on the next check.")
            self.run_check()
        if self.auth:
            try:
                self.preferences["monitoring_enabled"] = self.monitor.active
                self.auth.save_monitoring_preferences(
                    monitoring_enabled=self.monitor.active,
                    check_interval_seconds=int(self.preferences.get("check_interval_seconds", 30)),
                    notify_in_app=self.notify_in_app,
                    notify_email=self.notify_email,
                )
                self.monitoring_pref_var.set(self.monitor.active)
            except Exception as error:
                self.notice.config(text=f"Monitoring state changed locally; cloud preference save failed: {error}")
        self.refresh()

    # ----- shared by UC4 and UC16 -----
    @staticmethod
    def section_label(section_id):
        return SECTIONS[section_id].name if section_id in SECTIONS else f"Class #{section_id}"

    def check_source_name(self):
        """UC2: name of the data source the monitor checks against."""
        return getattr(self.provider, "source_name", "Sample data")

    def toggle_sample_session(self):
        if self.provider.session == "Connected":
            self.provider.session = "Disconnected"
            self.monitor.active = False
            self.notice.config(text=f"{self.check_source_name()} checks paused. Monitoring stopped.")
        else:
            self.provider.session = "Connected"
            self.notice.config(text=f"{self.check_source_name()} checks connected. Start monitoring on the Watchlist tab.")
        self.refresh()

    def stage_opening(self):
        selected = self.watch.selection()
        watched = self.monitor.watched()
        if not self.monitor.active or not watched:
            self.notice.config(text="Start monitoring before staging a seat opening.")
            return
        key = selected[0] if selected else watched[0]
        # UC4 demo: alternate Open/Closed so history shows both directions.
        target = "Closed" if self.status(key) == "Open" else "Open"
        self.provider.staged[key] = target
        self.notice.config(text=f"{target} staged for {self.section_label(key)}. Waiting for the next check.")

    # ----- UC4 -----
    def view_history(self):
        selected = self.watch.selection()
        key = selected[0] if selected else None
        self.refresh()
        if key in self.history_keys:
            self.history_filter.current(self.history_keys.index(key))
        self.refresh()
        self.tabs.select(2)

    def _on_tab_changed(self, _event=None):
        try:
            if self.tabs.index(self.tabs.select()) == 2:
                self.cloud_history, self.cloud_history_tried = None, 0.0  # reload when History opens
                self.refresh_history()
        except tk.TclError:
            pass

    def load_cloud_history(self):
        """UC4: read this user's availability history from Supabase."""
        if not self.auth:
            return None
        if self.cloud_history is None and time.monotonic() - self.cloud_history_tried > 30:
            self.cloud_history_tried = time.monotonic()
            try:
                self.cloud_history = self.auth.get_availability_history()
                self.cloud_history_error = None
            except Exception as error:
                self.cloud_history = None
                self.cloud_history_error = str(error)
        return self.cloud_history

    def upload_history(self):
        """UC4: upload new local history rows to Supabase in the background."""
        if not self.auth or self.history_upload_running:
            return
        db = self.monitor.db
        rows = [row for row in history_module.unsynced_rows(db) if row[1] in SECTIONS]
        if not rows:
            return
        self.history_upload_running = True
        auth, sections = self.auth, {row[1]: SECTIONS[row[1]] for row in rows}

        def work():
            for history_id, section, at, before, after in rows:
                try:
                    auth.add_availability_history(sections[section], before, after, at)
                    self.history_uploads.put((history_id, None))
                except Exception as error:
                    self.history_uploads.put((history_id, str(error)))
                    break
            self.history_uploads.put(None)

        threading.Thread(target=work, name="beachwatch-history-upload", daemon=True).start()

    def _drain_history_uploads(self):
        while True:
            try:
                item = self.history_uploads.get_nowait()
            except queue.Empty:
                return
            if item is None:
                self.history_upload_running = False
                continue
            history_id, error = item
            if error:
                self.cloud_history_error = error
            else:
                history_module.mark_synced(self.monitor.db, history_id,
                                           datetime.now().astimezone().isoformat(timespec="seconds"))
                self.cloud_history, self.cloud_history_tried = None, 0.0  # new row in Supabase; reload

    def refresh_history(self):
        db = self.monitor.db
        cloud = self.load_cloud_history() if self.auth else None
        keys = history_module.history_sections(db, self.monitor.watched())
        for record in cloud or []:
            class_number = str(record.get("class_nbr") or "")
            if class_number and class_number not in keys:
                keys.append(class_number)
        current_key = self.history_keys[self.history_filter.current()] if self.history_filter.current() > 0 else ""
        self.history_keys = ["", *keys]
        self.history_filter.config(values=["All sections", *(self.section_label(key) for key in keys)])
        self.history_filter.current(self.history_keys.index(current_key) if current_key in self.history_keys else 0)
        selected_key = self.history_keys[self.history_filter.current()]
        newest = self.history_order.get() != "Oldest first"
        source = ""
        try:
            if cloud is not None:
                rows = history_module.cloud_history_rows(cloud, selected_key or None, newest_first=newest)
                source = " · saved in your BeachWatch account (Supabase)"
            else:
                rows = history_module.history_rows(db, selected_key or None, newest_first=newest)
                if self.auth:
                    source = (" · Supabase history unavailable, showing this computer's copy"
                              f" ({self.cloud_history_error})" if self.cloud_history_error else "")
        except sqlite3.Error as error:
            self.fill(self.history, [])
            self.history_status.config(text=f"Could not load availability history: {error}")
            return
        self.fill(self.history, (("h" + str(key), (display_time(at), self.section_label(section), before, after))
                  for key, section, at, before, after in rows))
        if rows:
            self.history_status.config(text=f"{len(rows)} recorded change{'s' if len(rows) != 1 else ''} · "
                                            f"{'newest' if newest else 'oldest'} first{source}")
        else:
            self.history_status.config(text=history_module.empty_history_message(
                self.section_label(selected_key) if selected_key else None))

    def expire_session(self):
        if self.session_linked and self.mycsulb_auth.is_connected():
            # UC16 <- UC1: end the real session; the next sync reports it as expired.
            self.mycsulb_auth.close(forget=True)
            self.sync_mycsulb_session()
            self.refresh()
            return
        self.provider.session = "Expired"
        self.run_check()
        self.refresh()

    def restore_mycsulb(self):
        """UC1: reconnect from the session saved at the last login, without a window."""
        if not self.session_linked or self.mycsulb_auth.context is not None:
            return
        if self.mycsulb_auth.has_saved_session() is not True:
            return
        self.notice.config(text="Reconnecting MyCSULB from your saved session…")
        self.root.update_idletasks()
        if self.mycsulb_auth.restore_saved_session():
            self.notice.config(text="MyCSULB reconnected from your saved session. No login window needed.")
        else:
            self.notice.config(text="Your saved MyCSULB session expired. Click Connect to MyCSULB to sign in again.")
        self.refresh()

    # ----- UC16 -----
    def sync_mycsulb_session(self):
        """UC16 <- UC1: follow the real MyCSULB session and stop checks when it ends."""
        connected = self.mycsulb_auth.is_connected()
        state = health_module.mycsulb_session_state(
            connected, self.mycsulb_login_pending and self.mycsulb_auth.context is not None,
            self.mycsulb_was_connected)
        if connected:
            self.mycsulb_was_connected = True
        previous, self.mycsulb_state = self.mycsulb_state, state
        if not self.session_linked:
            return state
        if state == health_module.MYCSULB_CONNECTED:
            if self.provider.session != "Connected":
                self.provider.session = "Connected"
        elif state == health_module.MYCSULB_EXPIRED:
            self.provider.session = "Expired"
            if self.monitor.active:
                self.monitor.check()  # records "session expired" per section and stops monitoring
            if previous != state:
                self.notice.config(text="Your MyCSULB session ended. Monitoring is paused; "
                                        "reconnect MyCSULB on the System Health tab to resume.")
        else:
            self.provider.session = "Disconnected"
            self.monitor.active = False
        return state

    def reconnect_session(self):
        if self.session_linked:
            if not self.mycsulb_auth.is_connected():
                self.resume_after_login = True
                self.toggle_mycsulb()
                if self.mycsulb_login_pending:
                    self.notice.config(text="Sign in to MyCSULB in the Chromium window. BeachWatch "
                                            "reconnects and resumes monitoring by itself after that.")
                return
            self.sync_mycsulb_session()
        self.provider.session = "Connected"
        if self.monitor.watched():
            self.monitor.active = True
            self.monitor.check()
            self.notice.config(text="Session reconnected. Monitoring resumed and a check ran.")
        else:
            self.notice.config(text="Session reconnected. Add a section to start monitoring.")
        self.refresh()

    def run_check_now(self):
        if self.provider.session != "Connected":
            self.notice.config(text="The check session is not connected. Use Reconnect session first.")
        elif not self.monitor.watched():
            self.notice.config(text="Add a section to your watchlist before running a check.")
        else:
            self.provider.offline = not self.connectivity.is_online
            self.monitor.check()
            self.notice.config(text="Check finished. See the System Health table for the result.")
        self.refresh()

    def toggle_network_loss(self):
        self.connectivity.simulated_offline = not self.connectivity.simulated_offline
        self.provider.offline = not self.connectivity.is_online
        if self.connectivity.simulated_offline:
            self.notice.config(text="Network loss simulated. Checks will fail and last known results are kept.")
        else:
            self.notice.config(text="Network restored. Press Retry check or wait for the next check.")
        self.refresh()

    def toggle_lookup_failure(self):
        selected = self.section_health.selection() or self.watch.selection()
        watched = self.monitor.watched()
        key = selected[0] if selected else (watched[0] if watched else None)
        if key is None:
            self.notice.config(text="Add a section to your watchlist first.")
            return
        if key in self.provider.failing:
            self.provider.failing.discard(key)
            self.notice.config(text=f"Lookup for {self.section_label(key)} works again. Retry the check.")
        else:
            self.provider.failing.add(key)
            self.notice.config(text=f"Lookup failure simulated for {self.section_label(key)} on the next check.")
        self.refresh()

    def do_recovery_action(self):
        selected = self.section_health.selection()
        watched = self.monitor.watched()
        key = selected[0] if selected else (watched[0] if watched else None)
        if key is None:
            self.notice.config(text="Add a section to your watchlist first.")
            return
        action = self.section_health_info(key)["action"]
        if action in (health_module.ACTION_RECONNECT, health_module.ACTION_CONNECT):
            self.reconnect_session()
        elif action == health_module.ACTION_START:
            if self.provider.session != "Connected" and not self.session_linked:
                self.provider.session = "Connected"
            if not self.monitor.active:
                self.toggle_monitor()
            else:
                self.run_check_now()
        elif action == health_module.ACTION_WAIT_NETWORK:
            self.connectivity.check_now()
            if self.connectivity.is_online:
                self.run_check_now()
            else:
                self.notice.config(text="Still offline. Last known results are kept; try again when you are back online.")
                self.refresh()
        elif action == health_module.ACTION_RETRY:
            self.run_check_now()
        else:
            self.notice.config(text=f"{self.section_label(key)} is healthy. No action needed.")

    def section_health_info(self, section_id):
        return health_module.section_health(
            self.monitor.db, section_id,
            interval_seconds=int(self.preferences.get("check_interval_seconds", 30)),
            monitoring_active=self.monitor.active,
            session_state=self.provider.session,
            online=self.connectivity.is_online,
            mycsulb_state=self.mycsulb_state if self.session_linked else None,
        )

    def refresh_section_health(self):
        watched = self.monitor.watched()
        healths = []
        rows = []
        for key in watched:
            info = self.section_health_info(key)
            healths.append(info)
            rows.append((key, (self.section_label(key), info["observed"] or "Unknown",
                               display_time(info["last_ok"]) if info["last_ok"] else "Never",
                               info["state"], info["action"])))
        self.fill(self.section_health, rows)
        self.network_button.config(text="Restore network" if self.connectivity.simulated_offline
                                   else "Simulate network loss")
        counts = health_module.summarize(healths)
        session_text = (f"MyCSULB session · {self.mycsulb_state}     |     Live checks · {self.check_source_name()}"
                        if self.session_linked
                        else f"Check session ({self.check_source_name()}) · {self.provider.session}")
        return (f"{session_text}     |     "
                f"Network · {self.connectivity.label()}     |     "
                f"Current · {counts['Current']}   Stale · {counts['Stale']}   Failing · {counts['Failing']}")

    def run_check(self):
        self.monitor.check()
        if self.provider.session == "Expired":
            self.notice.config(text="Check session expired. Reconnect, then start monitoring again.")

    def tick(self):
        self.connectivity.check_async()
        if self.session_linked:
            self.mycsulb_auth.keep_alive()
        self.sync_mycsulb_session()
        self.provider.offline = not self.connectivity.is_online
        if self.monitor.active:
            self.run_check()
        self.refresh()
        interval_ms = int(self.preferences.get("check_interval_seconds", 30)) * 1000
        self.root.after(max(1000, interval_ms), self.tick)

    def show_alert(self, section, before, after):
        popup = tk.Toplevel(self.root)
        popup.title("BeachWatch · Desktop alert")
        popup.transient(self.root)
        popup.attributes("-topmost", True)
        ttk.Label(popup, text=SECTIONS[section].name, style="Title.TLabel", padding=(16, 14, 16, 4)).pack()
        ttk.Label(popup, text=f"Availability changed from {before} to {after}.", padding=(16, 4, 16, 10)).pack()
        def dismiss():
            self.stop_alarm()
            popup.destroy()

        label = "Stop alarm and dismiss" if self.notifier.alarm.ringing else "Dismiss"
        ttk.Button(popup, text=label, command=dismiss).pack(pady=(0, 12))
        popup.protocol("WM_DELETE_WINDOW", dismiss)
        self.root.bell()
        self.popups = [item for item in self.popups if item.winfo_exists()]
        self.popups.append(popup)

    # ---- UC5 Multi-Platform Notifications (Sena Matsuzoe) -------------------
    def _account_email(self):
        """Where email alerts go: the saved alert address, else the login email."""
        if getattr(self, "alert_email", ""):
            return self.alert_email
        return (self.auth.user or {}).get("email", "") if self.auth else ""

    def deliver_alert(self, section_key, before, after, event_id=None, test=False):
        """Send one alert on a worker thread so SMTP never freezes the window."""
        section = SECTIONS[section_key]
        alert = alert_from_section(section, before, after)
        desktop_enabled = self.notify_in_app
        email_enabled = self.notify_email
        alarm_enabled = self.notify_alarm
        push_enabled = self.notify_push
        push_topic = self.push_topic
        account_email = self._account_email()
        user_id = (self.auth.user or {}).get("id") if self.auth else None

        def work():
            report = self.notifier.dispatch(
                alert, desktop_enabled=desktop_enabled, email_enabled=email_enabled,
                alarm_enabled=alarm_enabled, push_enabled=push_enabled,
                account_email=account_email, push_topic=push_topic, force=test,
            )
            sync_error = None
            if self.auth and not report.skipped_duplicate:
                if (self.auth.user or {}).get("id") != user_id:
                    sync_error = "account changed before saving; not saved"
                    self.delivery_results.put((event_id, section_key, alert, report, sync_error, test))
                    return
                try:
                    self.auth.add_availability_notification(
                        section, before, after, delivery=report.summary(),
                        title_prefix="[Test] " if test else "",
                    )
                except Exception as error:  # recorded, shown in the dashboard
                    sync_error = str(error)
            self.delivery_results.put((event_id, section_key, alert, report, sync_error, test))

        threading.Thread(target=work, daemon=True).start()

    def _drain_delivery_results(self):
        """Apply finished deliveries on the Tk thread."""
        changed = False
        while True:
            try:
                event_id, key, alert, report, sync_error, test = self.delivery_results.get_nowait()
            except queue.Empty:
                break
            changed = True
            state = report.summary() + (" · Supabase save failed" if sync_error else
                                        (" · Saved" if self.auth and not report.skipped_duplicate else ""))
            if event_id is not None:
                self.monitor.mark_delivery(event_id, state)
            if test:
                self.test_alerts.insert(0, (alert, state))
            # A ringing alarm always gets a popup, so "Stop alarm" is one click
            # away even when desktop notifications are off.
            desktop_shown = self.notify_in_app and any(r.channel == "Desktop" for r in report.results)
            if not report.skipped_duplicate and (desktop_shown or self.notifier.alarm.ringing):
                try:
                    self.show_alert(key, alert.before, alert.after)
                except tk.TclError:
                    pass
            failures = "; ".join(f"{r.channel}: {r.detail}" for r in report.failures)
            if sync_error:
                failures = (failures + "; " if failures else "") + f"Supabase: {sync_error}"
            prefix = "Test alert" if test else f"{SECTIONS[key].name} changed {alert.before} → {alert.after}"
            self.notice.config(text=f"{prefix}: {report.summary()}" + (f" ({failures})" if failures else ""))
        return changed

    def poll_deliveries(self):
        if self._drain_delivery_results():
            self.refresh()
        self._update_alarm_button()  # the alarm may have hit its safety limit
        self.root.after(400, self.poll_deliveries)

    def send_test_alert(self):
        """Run the full alert pipeline for one watched section (UC5 demo/test)."""
        watched = [key for key in self.monitor.watched() if key in SECTIONS]
        if not watched:
            self.notice.config(text="Add a section to your watchlist before sending a test alert.")
            return
        if not (self.notify_in_app or self.notify_email or self.notify_alarm or self.notify_push):
            self.notice.config(text="Enable at least one notification channel in System Health first.")
            return
        selected = self.watch.selection()
        key = selected[0] if selected and selected[0] in SECTIONS else watched[0]
        before = self.status(key)
        after = "Closed" if before.lower().startswith("open") else "Open"
        self.notice.config(text=f"Sending test alert for {SECTIONS[key].name}…")
        self.deliver_alert(key, before, after, test=True)

    def copy_push_topic(self):
        if not self.push_topic:
            self.notice.config(text="Sign in to get your phone push topic.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.push_topic)
        self.notice.config(text="Push topic copied. Paste it into the ntfy app to subscribe.")

    def new_push_topic(self):
        """Replace this account's topic (e.g. if it was shared by mistake)."""
        if not self.auth or not hasattr(self.auth, "ensure_push_topic"):
            self.notice.config(text="Sign in to get your phone push topic.")
            return
        if not messagebox.askyesno(
                "New push topic",
                "Create a new topic? Your phone will stop getting alerts until you "
                "subscribe to the new topic in the ntfy app.", parent=self.root):
            return
        try:
            self.push_topic = self.auth.ensure_push_topic(regenerate=True)
        except Exception as error:
            messagebox.showerror("Could not create a new topic", str(error), parent=self.root)
            return
        self.push_topic_var.set(self.push_topic)
        self.notice.config(text="New push topic saved to your account. Subscribe to it in the ntfy app.")
        self.refresh()

    def stop_alarm(self):
        """Dismiss the persistent audible alarm (UC5)."""
        if self.notifier.alarm.dismiss():
            self.notice.config(text="Alarm stopped.")
        self._update_alarm_button()

    def _update_alarm_button(self):
        button = getattr(self, "stop_alarm_button", None)
        if button is not None:
            button.config(state="normal" if self.notifier.alarm.ringing else "disabled")

    def channel_kwargs(self):
        return dict(desktop_enabled=self.notify_in_app, email_enabled=self.notify_email,
                    alarm_enabled=self.notify_alarm, push_enabled=self.notify_push,
                    account_email=self._account_email(), push_topic=self.push_topic)

    def refresh(self):
        self._drain_delivery_results()
        self._drain_history_uploads()
        self.sync_mycsulb_session()
        self.upload_history()
        for event_id, section, before, after in self.monitor.pending():
            if section not in SECTIONS:
                self.monitor.mark_delivery(event_id, "Failed · section not in catalog")
                continue
            self.monitor.mark_delivery(event_id, "Sending…")
            self.deliver_alert(section, before, after, event_id=event_id)

        connected = self.mycsulb_auth.is_connected()
        if connected:
            session_label = "MyCSULB Enrollment Cart · Connected"
            button_label = "Disconnect MyCSULB"
        elif self.mycsulb_login_pending and self.mycsulb_auth.context is not None:
            session_label = "MyCSULB · Login in progress"
            button_label = "Cancel MyCSULB login"
        else:
            session_label = "MyCSULB Enrollment Cart · Disconnected"
            button_label = "Connect to MyCSULB"
        self.session.config(text=session_label)
        self.account.config(text=button_label)
        self.expire.config(state="normal" if self.monitor.active else "disabled")
        self.monitor_button.config(text="Stop monitoring" if self.monitor.active else "Start monitoring")
        if isinstance(self.provider, CsulbScheduleProvider):
            self.sample_session_button.config(text="Pause live checks" if self.provider.session == "Connected"
                                              else "Resume live checks")
        else:
            self.sample_session_button.config(text="Disconnect sample session" if self.provider.session == "Connected"
                                              else "Connect sample data session")
        running = "Active" if self.monitor.active else "Stopped"
        watched = self.monitor.watched()
        self.fill(self.watch, ((key, (SECTIONS[key].name, self.status(key), running)) for key in watched if key in SECTIONS))
        self.search()

        db = self.monitor.db
        self.refresh_history()
        delivery_rows = [
            (f"test-{index}", (alert.detected_at.strftime("%b %d, %I:%M:%S %p"),
                               f"[Test] {alert.course} · Section {alert.section_number}",
                               f"{alert.before} → {alert.after}", state))
            for index, (alert, state) in enumerate(self.test_alerts)
        ]
        delivery_rows += [
            (str(key), (display_time(at), SECTIONS[section].name if section in SECTIONS else section,
                        f"{before} → {after}", state))
            for key, section, at, before, after, state in db.execute("""
                select history.id, section, at, before, after, status from history
                join deliveries on history_id = history.id order by history.id desc
            """)
        ]
        self.fill(self.deliveries, delivery_rows)

        checks = db.execute("select id, section, at, status, error from checks order by id desc limit 25").fetchall()
        latest_success = db.execute("select at from checks where error is null order by id desc limit 1").fetchone()
        latest_failure = db.execute("select at from checks where error is not null order by id desc limit 1").fetchone()
        failures = db.execute("select count(*) from checks where error is not null").fetchone()[0]
        self.health.config(text=f"Monitoring · {running}     |     Local database · Available     |     Watching · {len(watched)}\n"
                                f"Last success · {display_time(latest_success[0]) if latest_success else 'None yet'}\n"
                                f"Last failure · {display_time(latest_failure[0]) if latest_failure else 'None yet'}     |     Failed checks · {failures}\n"
                                + self.refresh_section_health() + "\n"
                                + self.notification_health_text())
        self.channel_label.config(text=self.notifier.channel_status(**self.channel_kwargs()))
        self._update_alarm_button()
        self.fill(self.checks, ((str(key), (display_time(at), self.section_label(section), error or status))
                  for key, section, at, status, error in checks))

        if self.auth:
            try:
                cloud_rows = self.auth.get_notification_history()
                self.fill(
                    self.cloud_notifications,
                    (
                        (str(row["id"]), (
                            local_time_text(row.get("created_at")),
                            row.get("title") or "BeachWatch notification",
                            row.get("message") or "",
                        ))
                        for row in cloud_rows
                    ),
                )
            except Exception as error:
                self.fill(self.cloud_notifications, [
                    ("sync-error", ("Unavailable", "Could not load Supabase history", str(error)))
                ])

    def notification_health_text(self):
        """UC16 notification health lines (Sena Matsuzoe)."""
        status = self.notifier.channel_status(**self.channel_kwargs())
        ok = self.notifier.last_success
        bad = self.notifier.last_failure
        ok_text = f"{ok[0].strftime('%b %d, %I:%M:%S %p')} ({ok[1]})" if ok else "None yet"
        bad_text = (f"{bad[0].strftime('%b %d, %I:%M:%S %p')} ({bad[1]})" if bad else "None")
        return (f"{status}\n"
                f"Last alert delivered · {ok_text}\n"
                f"Last alert failure · {bad_text}     |     Failed deliveries · {self.notifier.failure_count}")

    def reset(self):
        if messagebox.askyesno("Reset demo", "Clear this local demo's watchlist, history, and alerts?", parent=self.root):
            self.monitor.reset()
            self.provider.session = "Disconnected"
            self.provider.staged.clear()
            self.provider.offline = False
            self.provider.failing.clear()
            self.connectivity.simulated_offline = False
            for popup in self.popups:
                if popup.winfo_exists():
                    popup.destroy()
            self.popups.clear()
            self.query.set("")
            self.history_filter.current(0)
            self.notice.config(text="Demo reset. Connect the demo account to start again.")
            self.refresh()
            self.tabs.select(0)


def launch_dashboard(account_root, auth):
    """Launch the dashboard after restoring account preferences and cloud watchlist."""
    root = tk.Tk()
    provider = make_provider()
    user_id = (auth.user or {}).get("id", "local")
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", user_id)
    db_path = Path(__file__).with_name(f"beachwatch_{safe_id}.sqlite3")
    db = sqlite3.connect(str(db_path))
    try:
        monitor = Monitor(db, provider)

        # Load the live catalog before syncing saved watchlist entries.
        # Watchlist IDs in the local monitor are class numbers, while Supabase
        # stores course_sections.id as the foreign key.
        catalog_rows = auth.get_course_catalog(semester_id=1)
        loaded_sections = {}
        for row in catalog_rows:
            class_number = str(row.get("class_nbr") or "").strip()
            if not class_number:
                continue
            subject = str(row.get("subject") or "").strip()
            catalog_number = str(row.get("catalog_nbr") or "").strip()
            course_code = " ".join(part for part in (subject, catalog_number) if part)
            loaded_sections[class_number] = Section(
                course=course_code,
                title=str(row.get("title") or ""),
                number=str(row.get("section_nbr") or ""),
                class_number=class_number,
                meeting=str(row.get("time_display") or ""),
                initial_status=str(row.get("status") or "Unknown"),
                professor=str(row.get("instructor_name") or ""),
                days=str(row.get("days") or ""),
                time_display=str(row.get("time_display") or ""),
                units=str(row.get("units") or ""),
                instruction_type=str(row.get("instruction_type") or ""),
                session_type=str(row.get("session_type") or ""),
                location=str(row.get("location") or ""),
                comments=str(row.get("comments") or ""),
                session=str(row.get("session") or ""),
                database_id=int(row["id"]) if row.get("id") is not None else None,
            )
        if not loaded_sections:
            raise RuntimeError("Supabase returned no Spring 2027 course sections; watchlist sync was not attempted.")
        SECTIONS.clear()
        SECTIONS.update(loaded_sections)

        preferences = {
            "monitoring_enabled": False,
            "check_interval_seconds": 30,
            "notify_in_app": True,
            "notify_email": False,
        }
        try:
            preferences = auth.get_monitoring_preferences()
        except Exception as error:
            messagebox.showwarning(
                "Monitoring preferences unavailable",
                "Could not load your saved preferences. Defaults will be used.\\n\\n"
                + str(error),
                parent=root,
            )

        # Migrate local-only watchlist entries, then make Supabase authoritative.
        try:
            for local_section_id in monitor.watched():
                if local_section_id in SECTIONS:
                    auth.add_watchlist_section(SECTIONS[local_section_id])

            cloud_class_numbers = set(auth.get_watchlist_class_numbers())
            class_to_demo_id = {
                section.class_number: section_id
                for section_id, section in SECTIONS.items()
            }
            cloud_section_ids = [
                class_to_demo_id[class_number]
                for class_number in cloud_class_numbers
                if class_number in class_to_demo_id
            ]
            monitor.replace_watchlist(cloud_section_ids)
        except Exception as error:
            messagebox.showwarning(
                "Cloud watchlist sync unavailable",
                "Your local watchlist was preserved, but Supabase sync failed.\\n\\n"
                + str(error),
                parent=root,
            )

        for section_id in SECTIONS:
            last = monitor.latest(section_id)
            if last:
                provider.staged[section_id] = last[0]

        dashboard = BeachWatch(
            root, monitor, provider, auth=auth, account_root=account_root,
            preferences=preferences,
        )
        root._beachwatch_dashboard = dashboard.mycsulb_auth
        def close_dashboard():
            try:
                dashboard_auth = getattr(root, "_beachwatch_dashboard", None)
                if dashboard_auth:
                    dashboard_auth.close()
            finally:
                root.destroy()
                account_root.destroy()

        # Close the persistent UC1 browser when the dashboard exits.
        root.protocol("WM_DELETE_WINDOW", close_dashboard)
        root.mainloop()
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=None, help="Optional SQLite database path.")
    args = parser.parse_args()
    # Standalone demo mode remains available for local UI testing.
    root = tk.Tk()
    provider = DemoProvider()
    db_path = args.db or str(Path(__file__).with_name("beachwatch_demo.sqlite3"))
    db = sqlite3.connect(db_path)
    try:
        monitor = Monitor(db, provider)
        BeachWatch(root, monitor, provider)
        root.mainloop()
    finally:
        db.close()


if __name__ == "__main__":
    main()
