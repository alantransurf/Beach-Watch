"""Tests for UC2 Automatic Class Monitoring (Samuel Garcia). No network is used."""
from __future__ import annotations

import sqlite3
import unittest
import urllib.error

import beachwatch_demo as app
from csulb_schedule import (
    CsulbScheduleProvider,
    ScheduleUnavailable,
    SectionNotFound,
    SessionExpired,
    parse_subject_page,
    subject_file_name,
    subject_from_course,
    subject_url,
)

DOT = ('<div class="dot"><img src="https://web.csulb.edu/depts/enrollment/registration/assets/green_dot.png" '
       'width="16" height="16" alt="Seats available" title="Seats available" /></div>')
ZERO_COST = ('<div class="dot"><img src="https://www.csulb.edu/sites/default/files/images/no_cost.png" '
             'alt="Zero Cost Course Materials" title="Zero Cost Course Materials" /></div>')
HEADER = ('<tr><th scope="col">SEC.</th><th scope="col">CLASS #</th><th scope="col">NO MATERIAL <br/> COST </th>'
          '<th scope="col">RESERVE <br/> CAPACITY </th><th scope="col">CLASS NOTES</th><th scope="col">TYPE</th>'
          '<th scope="col">DAYS</th><th scope="col">TIME</th><th scope="col">OPEN SEATS <br/> as of 12/12 05:02:25</th>'
          '<th scope="col">LOCATION</th><th scope="col">INSTRUCTOR</th><th scope="col">COMMENT</th></tr>')


def row(sec, class_number, seats, material=""):
    return (f'<tr><th scope="row">{sec}</th><td>{class_number}</td><td>{material}</td><td></td><td></td>'
            f'<td>SEM</td><td>MW</td><td>1-1:50PM</td><td>{seats}</td><td>ECS-413</td><td>Staff</td>'
            f'<td>Class instruction is: Face to Face - On Campus.</td></tr>')


def page(*rows):
    return ('<html><body><table class="courseHeader"><tr><td>CECS 323</td></tr></table>'
            f'<table class="sectionTable">{HEADER}{"".join(rows)}</table></body></html>')


SAMPLE = page(row("01", "7190", DOT), row("02", "7994", "", ZERO_COST), row("03", "6194", DOT, ZERO_COST))


class ParserTests(unittest.TestCase):
    def test_green_dot_is_open_and_blank_is_closed(self):
        statuses, as_of = parse_subject_page(SAMPLE)
        self.assertEqual(statuses, {"7190": "Open", "7994": "Closed", "6194": "Open"})
        self.assertEqual(as_of, "12/12 05:02:25")

    def test_zero_cost_icon_is_not_mistaken_for_open_seats(self):
        statuses, _ = parse_subject_page(page(row("01", "1111", "", ZERO_COST)))
        self.assertEqual(statuses["1111"], "Closed")

    def test_page_without_sections_is_a_failure(self):
        with self.assertRaises(ScheduleUnavailable):
            parse_subject_page("<html><body>Maintenance</body></html>")

    def test_subject_file_names(self):
        self.assertEqual(subject_file_name("CECS"), "CECS")
        self.assertEqual(subject_file_name("C E"), "CzE")
        self.assertEqual(subject_file_name("A/ST"), "AxST")
        self.assertEqual(subject_file_name("R/ST"), "RxST")
        self.assertTrue(subject_url("C E").endswith("/Spring_2027/By_Subject/CzE.html"))
        self.assertEqual(subject_from_course("CECS 323"), "CECS")
        self.assertEqual(subject_from_course("C E 205"), "C E")


class ProviderTests(unittest.TestCase):
    def make(self, html=SAMPLE, **kwargs):
        self.calls = []

        def fetch(url):
            self.calls.append(url)
            if isinstance(html, Exception):
                raise html
            return html

        return CsulbScheduleProvider(lambda class_number: "CECS", fetch=fetch, **kwargs)

    def test_availability_matches_demo_provider_shape(self):
        provider = self.make()
        self.assertEqual(provider.session, "Connected")
        self.assertEqual(provider.availability("7190"), "Open")
        self.assertEqual(provider.availability("7994"), "Closed")
        self.assertEqual(provider.last_result["7190"].as_of, "12/12 05:02:25")

    def test_one_fetch_per_subject_within_cache_window(self):
        provider = self.make()
        provider.availability("7190")
        provider.availability("7994")
        self.assertEqual(len(self.calls), 1)

    def test_cache_expires(self):
        now = [0.0]
        provider = self.make(cache_seconds=60, clock=lambda: now[0])
        provider.availability("7190")
        now[0] = 61
        provider.availability("7190")
        self.assertEqual(len(self.calls), 2)

    def test_unknown_class_number(self):
        with self.assertRaises(SectionNotFound):
            self.make().availability("99999")

    def test_unreachable_page(self):
        with self.assertRaises(ScheduleUnavailable):
            self.make(urllib.error.URLError("offline")).availability("7190")

    def test_missing_subject_page(self):
        error = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        with self.assertRaises(SectionNotFound):
            self.make(error).availability("7190")

    def test_health_switches(self):
        provider = self.make()
        provider.failing.add("7190")
        with self.assertRaises(SectionNotFound):
            provider.availability("7190")
        provider.offline = True
        with self.assertRaises(ScheduleUnavailable) as caught:
            provider.availability("7994")
        self.assertTrue(str(caught.exception).startswith("Network offline"))
        self.assertEqual(self.calls, [], "no request is sent while offline")

    def test_expired_session(self):
        provider = self.make()
        provider.session = "Expired"
        with self.assertRaises(SessionExpired):
            provider.availability("7190")


class MonitorWithLiveProviderTests(unittest.TestCase):
    def setUp(self):
        self.html = [SAMPLE]
        self.fail = [None]

        def fetch(url):
            if self.fail[0]:
                raise self.fail[0]
            return self.html[0]

        self.provider = CsulbScheduleProvider(lambda c: "CECS", fetch=fetch, cache_seconds=0)
        self.db = sqlite3.connect(":memory:")
        self.monitor = app.Monitor(self.db, self.provider)
        self.monitor.watch("7994")
        self.monitor.watch("7190")
        self.monitor.active = True

    def tearDown(self):
        self.db.close()

    def test_seat_opening_is_recorded_as_a_change(self):
        self.monitor.check()
        self.assertEqual(self.monitor.pending(), [])
        self.html[0] = page(row("01", "7190", DOT), row("02", "7994", DOT))
        self.monitor.check()
        self.assertEqual([(s, b, a) for _, s, b, a in self.monitor.pending()], [("7994", "Closed", "Open")])

    def test_failed_check_is_recorded_but_not_a_change(self):
        self.monitor.check()
        self.fail[0] = urllib.error.URLError("offline")
        self.monitor.check()
        errors = self.db.execute("select section, error from checks where error is not null").fetchall()
        self.assertEqual(len(errors), 2)
        self.assertIn("unreachable", errors[0][1])
        self.assertTrue(self.monitor.active, "monitoring keeps retrying after a network failure")
        self.fail[0] = None
        self.monitor.check()
        self.assertEqual(self.monitor.pending(), [])

    def test_section_not_found_does_not_stop_other_sections(self):
        self.monitor.watch("55555")
        self.monitor.check()
        self.assertEqual(self.monitor.latest("7190"), ("Open",))
        self.assertEqual(self.monitor.latest("7994"), ("Closed",))
        error = self.db.execute("select error from checks where section = '55555'").fetchone()[0]
        self.assertIn("not found", error)

    def test_session_expired_stops_monitoring(self):
        self.provider.session = "Expired"
        self.monitor.check()
        self.assertFalse(self.monitor.active)

    def test_demo_switch_keeps_sample_data(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"BEACHWATCH_DATA_SOURCE": "demo"}):
            self.assertIsInstance(app.make_provider(), app.DemoProvider)
        with mock.patch.dict(os.environ, {"BEACHWATCH_DATA_SOURCE": ""}):
            self.assertIsInstance(app.make_provider(), CsulbScheduleProvider)


if __name__ == "__main__":
    unittest.main()
