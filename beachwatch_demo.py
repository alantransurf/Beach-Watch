"""Offline BeachWatch presentation demo. Run with Python 3 and Tkinter."""

import argparse
import sqlite3
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk


@dataclass(frozen=True)
class Section:
    course: str
    title: str
    number: str
    class_number: str
    meeting: str
    initial_status: str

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


class SessionExpired(Exception):
    pass


class DemoProvider:
    def __init__(self):
        self.session = "Disconnected"
        self.staged = {}

    def availability(self, section_id):
        if self.session != "Connected":
            raise SessionExpired("Demo session expired. Reconnect to resume checks.")
        return self.staged.get(section_id, SECTIONS[section_id].initial_status)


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


def display_time(value):
    return datetime.fromisoformat(value).strftime("%b %d, %I:%M:%S %p")


class BeachWatch:
    def __init__(self, root, monitor, provider):
        self.root = root
        self.monitor = monitor
        self.provider = provider
        self.selected = None
        self.popups = []
        root.title("BeachWatch · Demo Mode")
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
        tk.Label(header, text="DEMO MODE · SIMULATED MYCSULB", font=("Arial", 10, "bold"),
                 bg="#f2d184", fg="#182922", padx=12, pady=6).pack(side="right")

        controls = ttk.Frame(root, padding=(20, 12))
        controls.pack(fill="x")
        self.session = ttk.Label(controls, style="Status.TLabel")
        self.session.pack(side="left")
        self.account = ttk.Button(controls, command=self.toggle_session)
        self.account.pack(side="left", padx=12)
        ttk.Button(controls, text="Reset demo", command=self.reset).pack(side="right")

        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=20, pady=(0, 12))
        self.notice = ttk.Label(root, text="Connect the demo account, then search for CECS 323.", padding=(22, 0, 22, 12))
        self.notice.pack(fill="x")
        catalog = self.tab("Class Search", "Find a class")
        search = ttk.Frame(catalog)
        search.pack(fill="x", pady=(0, 12))
        ttk.Label(search, text="Course code or title").pack(side="left", padx=(0, 10))
        self.query = tk.StringVar()
        ttk.Entry(search, textvariable=self.query, width=34).pack(side="left")
        self.query.trace_add("write", self.search)
        self.catalog = self.table(catalog, ("Course / section", "Title", "Availability"), (220, 270, 120))
        self.catalog.bind("<<TreeviewSelect>>", self.select_class)
        self.details = ttk.Label(catalog, text="Select a section to see its class number and meeting time.", padding=(0, 10))
        self.details.pack(fill="x")
        self.add = ttk.Button(catalog, text="Add section to watchlist", state="disabled", command=self.add_watch)
        self.add.pack(anchor="w")

        watch = self.tab("Watchlist", "Watched sections")
        self.watch = self.table(watch, ("Course / section", "Last known status", "Monitoring"), (260, 180, 180))
        actions = ttk.Frame(watch)
        actions.pack(fill="x", pady=(12, 0))
        self.monitor_button = ttk.Button(actions, command=self.toggle_monitor)
        self.monitor_button.pack(side="left")
        ttk.Button(actions, text="Stage seat opening", command=self.stage_opening).pack(side="left", padx=8)
        ttk.Button(actions, text="Remove selected", command=self.remove_watch).pack(side="right")
        ttk.Label(watch, text="While active, checks run every 3 seconds. Staging an opening changes the next simulated result.",
                  wraplength=650, padding=(0, 12)).pack(anchor="w")

        history = self.tab("History", "Availability changes")
        history_controls = ttk.Frame(history)
        history_controls.pack(fill="x", pady=(0, 12))
        ttk.Label(history_controls, text="Section").pack(side="left", padx=(0, 10))
        self.history_filter = ttk.Combobox(history_controls, state="readonly", width=30,
                                           values=["All sections", *(section.name for section in SECTIONS.values())])
        self.history_filter.current(0)
        self.history_filter.pack(side="left")
        self.history_filter.bind("<<ComboboxSelected>>", lambda event: self.refresh())
        self.history = self.table(history, ("When", "Section", "Previous", "New"), (175, 230, 95, 95))

        health = self.tab("System Health", "Monitoring health")
        self.health = ttk.Label(health, style="Status.TLabel", justify="left")
        self.health.pack(anchor="w")
        self.expire = ttk.Button(health, text="Simulate session expiry", command=self.expire_session)
        self.expire.pack(anchor="w", pady=(4, 12))
        self.checks = self.table(health, ("When", "Section", "Result"), (160, 185, 355))

        alerts = self.tab("Notifications", "Desktop alert deliveries")
        self.deliveries = self.table(alerts, ("When", "Section", "Change", "Delivery"), (170, 205, 180, 110))
        self.search()
        self.refresh()
        self.root.after(3000, self.tick)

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
        table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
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

    def search(self, *_):
        terms = self.query.get().casefold().split()
        self.fill(self.catalog, (
            (key, (section.name, section.title, self.status(key))) for key, section in SECTIONS.items()
            if all(term in f"{section.name} {section.title} {key}".casefold() for term in terms)
        ))
        self.select_class()

    def select_class(self, _event=None):
        selected = self.catalog.selection()
        self.selected = selected[0] if selected else None
        if self.selected is None:
            self.details.config(text="Select a section to see its class number and meeting time.")
            self.add.config(state="disabled")
            return
        section = SECTIONS[self.selected]
        self.details.config(text=f"{section.title} · 3 units · Class {section.class_number}\n{section.meeting}")
        self.add.config(state="disabled" if self.selected in self.monitor.watched() else "normal")

    def add_watch(self):
        if self.selected:
            self.monitor.watch(self.selected)
            self.notice.config(text=f"Watching {SECTIONS[self.selected].name}.")
            self.refresh()
            self.tabs.select(1)

    def remove_watch(self):
        selected = self.watch.selection()
        if selected:
            self.monitor.unwatch(selected[0])
            if not self.monitor.watched():
                self.monitor.active = False
            self.notice.config(text="Section removed from the watchlist.")
            self.refresh()

    def toggle_session(self):
        if self.provider.session == "Connected":
            self.provider.session = "Disconnected"
            self.monitor.active = False
            self.notice.config(text="Demo account disconnected. Monitoring stopped.")
        else:
            self.provider.session = "Connected"
            self.notice.config(text="Demo account connected. Start monitoring from the Watchlist tab.")
        self.refresh()

    def toggle_monitor(self):
        if self.monitor.active:
            self.monitor.active = False
            self.notice.config(text="Monitoring stopped.")
        elif self.provider.session != "Connected" or not self.monitor.watched():
            self.notice.config(text="Connect the demo account and add a section before starting monitoring.")
        else:
            self.monitor.active = True
            self.notice.config(text="Monitoring started. Stage a seat opening to see an alert on the next check.")
            self.run_check()
        self.refresh()

    def stage_opening(self):
        selected = self.watch.selection()
        watched = self.monitor.watched()
        if not self.monitor.active or not watched:
            self.notice.config(text="Start monitoring before staging a seat opening.")
            return
        key = selected[0] if selected else watched[0]
        if self.status(key) == "Open" or self.provider.staged.get(key) == "Open":
            self.notice.config(text="This section is already open or has an opening queued.")
            return
        self.provider.staged[key] = "Open"
        self.notice.config(text=f"Opening staged for {SECTIONS[key].name}. Waiting for the next check.")

    def expire_session(self):
        self.provider.session = "Expired"
        self.run_check()
        self.refresh()

    def run_check(self):
        self.monitor.check()
        if self.provider.session == "Expired":
            self.notice.config(text="Demo session expired. Reconnect, then start monitoring again.")

    def tick(self):
        if self.monitor.active:
            self.run_check()
        self.refresh()
        self.root.after(3000, self.tick)

    def show_alert(self, section, before, after):
        popup = tk.Toplevel(self.root)
        popup.title("BeachWatch · Simulated desktop alert")
        popup.transient(self.root)
        popup.attributes("-topmost", True)
        ttk.Label(popup, text=SECTIONS[section].name, style="Title.TLabel", padding=(16, 14, 16, 4)).pack()
        ttk.Label(popup, text=f"Availability changed from {before} to {after}.", padding=(16, 4, 16, 10)).pack()
        ttk.Button(popup, text="Dismiss", command=popup.destroy).pack(pady=(0, 12))
        self.root.bell()
        self.popups = [item for item in self.popups if item.winfo_exists()]
        self.popups.append(popup)

    def refresh(self):
        for event_id, section, before, after in self.monitor.pending():
            try:
                self.show_alert(section, before, after)
            except tk.TclError:
                self.monitor.mark_delivery(event_id, "Failed")
            else:
                self.monitor.mark_delivery(event_id, "Displayed")
                self.notice.config(text=f"{SECTIONS[section].name} changed from {before} to {after}.")

        self.session.config(text=f"Demo account · {self.provider.session}")
        self.account.config(text={"Connected": "Disconnect", "Disconnected": "Connect demo account", "Expired": "Reconnect demo account"}[self.provider.session])
        self.expire.config(state="normal" if self.monitor.active else "disabled")
        self.monitor_button.config(text="Stop monitoring" if self.monitor.active else "Start monitoring")
        running = "Active" if self.monitor.active else "Stopped"
        watched = self.monitor.watched()
        self.fill(self.watch, ((key, (SECTIONS[key].name, self.status(key), running)) for key in watched))
        self.search()

        db = self.monitor.db
        history = db.execute("select id, section, at, before, after from history order by id desc").fetchall()
        filter_name = self.history_filter.get()
        self.fill(self.history, ((str(key), (display_time(at), SECTIONS[section].name, before, after))
                  for key, section, at, before, after in history
                  if filter_name in ("All sections", SECTIONS[section].name)))
        self.fill(self.deliveries, ((str(key), (display_time(at), SECTIONS[section].name, f"{before} → {after}", state))
                  for key, section, at, before, after, state in db.execute("""
                      select history.id, section, at, before, after, status from history
                      join deliveries on history_id = history.id order by history.id desc
                  """)))

        checks = db.execute("select id, section, at, status, error from checks order by id desc limit 25").fetchall()
        latest_success = db.execute("select at from checks where error is null order by id desc limit 1").fetchone()
        latest_failure = db.execute("select at from checks where error is not null order by id desc limit 1").fetchone()
        failures = db.execute("select count(*) from checks where error is not null").fetchone()[0]
        self.health.config(text=f"Monitoring · {running}     |     Local database · Available     |     Watching · {len(watched)}\n"
                                f"Last success · {display_time(latest_success[0]) if latest_success else 'None yet'}\n"
                                f"Last failure · {display_time(latest_failure[0]) if latest_failure else 'None yet'}     |     Failed checks · {failures}")
        self.fill(self.checks, ((str(key), (display_time(at), SECTIONS[section].name, error or status))
                  for key, section, at, status, error in checks))

    def reset(self):
        if messagebox.askyesno("Reset demo", "Clear this local demo's watchlist, history, and alerts?", parent=self.root):
            self.monitor.reset()
            self.provider.session = "Disconnected"
            self.provider.staged.clear()
            for popup in self.popups:
                if popup.winfo_exists():
                    popup.destroy()
            self.popups.clear()
            self.query.set("")
            self.history_filter.current(0)
            self.notice.config(text="Demo reset. Connect the demo account to start again.")
            self.refresh()
            self.tabs.select(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(Path(__file__).with_name("beachwatch_demo.sqlite3")))
    args = parser.parse_args()
    root = tk.Tk()
    provider = DemoProvider()
    db = sqlite3.connect(args.db)
    try:
        monitor = Monitor(db, provider)
        for section_id in SECTIONS:
            last = monitor.latest(section_id)
            if last:
                provider.staged[section_id] = last[0]
        BeachWatch(root, monitor, provider)
        root.mainloop()
    finally:
        db.close()


if __name__ == "__main__":
    main()
