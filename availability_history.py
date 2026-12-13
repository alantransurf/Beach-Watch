"""UC4 Availability History.

SRS FR-04: every detected availability change is stored with the section,
previous status, new status and detection time (Monitor.check writes it to the
local `history` table). A student can list one section's changes in
chronological order, newest or oldest first. Failed checks are never recorded
as changes.
"""
from __future__ import annotations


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
