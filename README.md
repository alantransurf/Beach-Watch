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
