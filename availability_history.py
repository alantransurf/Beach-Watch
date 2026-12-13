"""UC4 Availability History.

SRS FR-04: every detected availability change is stored with the section,
previous status, new status and detection time. Monitor.check writes it to the
local `history` table first (so a change is never lost while offline), and the
dashboard uploads it to the signed-in user's Supabase `availability_history`
table, which is the record the History tab shows. A student can list one section's changes in
chronological order, newest or oldest first. Failed checks are never recorded
as changes.
"""
from __future__ import annotations

from datetime import datetime


def history_rows(db, section_id=None, newest_first=True):
    """Stored availability changes, optionally for one section, in time order."""
    order = "desc" if newest_first else "asc"
    sql = "select id, section, at, before, after from history"
    params: tuple = ()
    if section_id:
        sql += " where section = ?"
        params = (section_id,)
    sql += f" order by at {order}, id {order}"
    return db.execute(sql, params).fetchall()


def history_sections(db, watched):
    """Sections offered in the History filter: watched ones, then any with history."""
    sections = list(watched)
    for (section_id,) in db.execute("select distinct section from history order by section"):
        if section_id not in sections:
            sections.append(section_id)
    return sections


def empty_history_message(section_label=None):
    if section_label:
        return f"No availability changes have been recorded for {section_label} yet."
    return "No availability changes have been recorded yet."


# ----------------------------------------------------------- Supabase sync
def ensure_sync_table(db):
    """Local bookkeeping: which history rows are already saved in Supabase."""
    with db:
        db.execute("create table if not exists history_sync (history_id integer primary key, synced_at text)")


def unsynced_rows(db, limit=50):
    ensure_sync_table(db)
    return db.execute(
        "select h.id, h.section, h.at, h.before, h.after from history h "
        "left join history_sync s on s.history_id = h.id where s.history_id is null "
        "order by h.id limit ?", (int(limit),)
    ).fetchall()


def mark_synced(db, history_id, synced_at):
    ensure_sync_table(db)
    with db:
        db.execute("insert or ignore into history_sync values (?, ?)", (history_id, synced_at))


def _local_iso(value):
    """Supabase returns UTC timestamps; show them in this computer's time zone."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds")
    except ValueError:
        return str(value or "")


def cloud_history_rows(records, section_id=None, newest_first=True):
    """Supabase availability_history rows -> (id, section, at, before, after), sorted."""
    rows = [
        (str(r.get("id")), str(r.get("class_nbr") or ""), _local_iso(r.get("changed_at")),
         str(r.get("previous_status") or ""), str(r.get("new_status") or ""))
        for r in records
        if not section_id or str(r.get("class_nbr") or "") == str(section_id)
    ]
    rows.sort(key=lambda row: (row[2], row[0]), reverse=newest_first)
    return rows
