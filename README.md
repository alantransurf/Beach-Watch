# BeachWatch
BeachWatch is a course monitoring and academic planning application designed specifically for California State University, Long Beach (CSULB) students.

## Core Features
- Automatic Class Monitoring
- Multi-Platform Notifications
- Smart Course Recommendations
- Professor Information & Ratings
- Degree & Prerequisite Tracking
- Schedule Planning
- Optional Auto-Enroll

## Team
- Alan Tran — Project Lead + Phase 1 Lead
- Sena Matsuzoe — Frontend/UI Lead + Phase 2 Lead
- Samuel Garcia — Backend/Data Lead + Phase 3 Lead
- Charlie Pham — Testing/Integration Lead + Phase 4 Lead
- Tony Nguyen — Documentation/Demo Lead

## Project Management
Notion is used as the team's primary Agile planning and project-management workspace. GitHub is used for source code, version control, collaboration, and future pull-request/code-review workflows.

## Communication
The team uses Discord for weekly meetings, quick communication, questions, and development updates.

## Live Class Monitoring (UC2)
`csulb_schedule.py` reads seat status from the public CSULB Schedule of Classes
(`web.csulb.edu/.../class_schedule/Spring_2027/By_Subject/<SUBJECT>.html`, no login needed).
For each watched class number, the monitor finds its row on the subject page:
a green "Seats available" dot means **Open**, an empty cell means **Closed**.
Limits: the public page does not separate Closed from Waitlist, and CSULB refreshes it
periodically (the "as of" time in its header), so checks are near-live, not real time.
Failed lookups (page unreachable, class not found) are saved as failed checks and retried;
they are never recorded as status changes. Set `BEACHWATCH_DATA_SOURCE=demo` to use the
sample-data provider instead. Tests: `python -m unittest test_live_monitoring`.

## Session link (UC16 ↔ UC1) and history in Supabase (UC4)
- With live checks, monitoring runs only while the MyCSULB session from UC1 is connected. If that
  session ends (signed out, timed out or the browser closed), System Health shows **Session expired**,
  monitoring stops and the recovery action reopens the MyCSULB login. A user's own Disconnect is not an expiry.
- Every detected availability change is uploaded to the signed-in user's Supabase
  `availability_history` table, and the History tab reads it from there. The local SQLite copy is only an
  upload queue, so changes found while offline are uploaded later.
- One-time database setup: run `supabase/migrations/20261213_availability_history.sql` in the Supabase SQL
  editor (creates the table with row-level security so each user sees only their own history).
