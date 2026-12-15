"""UC2 Automatic Class Monitoring: live seat status from the public CSULB Schedule of Classes.

Samuel Garcia. The MyCSULB (PeopleSoft) class-search page has not been inspected yet, so
this provider reads the public Schedule of Classes instead. It needs no login.

What the public page can and cannot tell us:
- Each section row has a CLASS # and an "OPEN SEATS as of <date time>" column.
  A green dot ("Seats available") means Open; an empty cell means no open seats, which we
  report as Closed. The page does not distinguish Closed from Waitlist.
- CSULB regenerates the page periodically (the header shows the time), so this is
  near-live, not real time.

The provider has the same shape as DemoProvider: a ``session`` attribute, a ``staged`` dict
(kept so the demo controls keep working) and ``availability(section_id) -> str``.
Failures raise exceptions, which Monitor.check records as failed checks, never as changes.
"""
from __future__ import annotations

import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Callable

BASE_URL = "https://web.csulb.edu/depts/enrollment/registration/class_schedule"
DEFAULT_TERM = "Spring_2027"
USER_AGENT = "BeachWatch/1.0 (CECS 491A student project)"
OPEN = "Open"
CLOSED = "Closed"


class SessionExpired(Exception):
    """The monitoring session is not connected (same meaning as in the demo)."""


class MonitoringError(Exception):
    """A check failed. It is recorded as a failed check, not as a status change."""


class ScheduleUnavailable(MonitoringError):
    """The CSULB schedule page could not be reached or read. Retry on the next check."""


class SectionNotFound(MonitoringError):
    """The class number is not on its subject's schedule page."""


@dataclass(frozen=True)
class AvailabilityResult:
    class_number: str
    status: str
    subject: str
    as_of: str = ""
    source_url: str = ""


def subject_file_name(subject: str) -> str:
    """CSULB file names replace spaces with 'z' and slashes with 'x',
    for example 'C E' -> 'CzE' and 'A/ST' -> 'AxST'."""
    cleaned = " ".join(subject.strip().upper().split())
    if not cleaned or not re.fullmatch(r"[A-Z /]+", cleaned):
        raise MonitoringError(f"Unsupported subject code: {subject!r}")
    return cleaned.replace(" ", "z").replace("/", "x")


def subject_url(subject: str, term: str = DEFAULT_TERM) -> str:
    return f"{BASE_URL}/{term}/By_Subject/{subject_file_name(subject)}.html"


class _SectionTableParser(HTMLParser):
    """Collects every row of every ``sectionTable`` as a list of cells.

    Each cell is (text, image_alts). Header rows are kept so the OPEN SEATS column
    can be found by name instead of by a fixed position.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[tuple[str, list[str]]]]] = []
        self._in_table = 0
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table":
            if "sectionTable" in (attrs.get("class") or "").split():
                self._in_table += 1
                self.tables.append([])
            elif self._in_table:
                self._in_table += 1
            return
        if not self._in_table:
            return
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = [[], []]
        elif tag == "img" and self._cell is not None:
            self._cell[1].append((attrs.get("alt") or attrs.get("title") or "").strip())
        elif tag == "br" and self._cell is not None:
            self._cell[0].append(" ")

    def handle_endtag(self, tag):
        if not self._in_table:
            return
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            text = " ".join("".join(self._cell[0]).split())
            self._row.append((text, self._cell[1]))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.tables[-1].append(self._row)
            self._row = None
        elif tag == "table":
            self._in_table -= 1

    def handle_data(self, data):
        if self._cell is not None:
            self._cell[0].append(data)


def parse_subject_page(html: str) -> tuple[dict[str, str], str]:
    """Return ({class_number: "Open"|"Closed"}, as_of_text) for one subject page."""
    parser = _SectionTableParser()
    parser.feed(html)
    statuses: dict[str, str] = {}
    as_of = ""
    for table in parser.tables:
        class_col = seats_col = None
        for row in table:
            labels = [text.upper() for text, _ in row]
            if any(label.startswith("OPEN SEATS") for label in labels):
                class_col = next((i for i, l in enumerate(labels) if l.startswith("CLASS #")), None)
                seats_col = next(i for i, l in enumerate(labels) if l.startswith("OPEN SEATS"))
                found = re.search(r"as of\s+(.+)", row[seats_col][0], re.IGNORECASE)
                if found and not as_of:
                    as_of = found.group(1).strip()
                continue
            if class_col is None or seats_col is None or len(row) <= max(class_col, seats_col):
                continue
            class_number = row[class_col][0].strip()
            if not class_number.isdigit():
                continue
            seat_text, seat_images = row[seats_col]
            has_seats = any("seats available" in alt.lower() for alt in seat_images)
            has_seats = has_seats or "seats available" in seat_text.lower()
            statuses[class_number] = OPEN if has_seats else CLOSED
    if not statuses:
        raise ScheduleUnavailable("Section lookup failed: the schedule page had no readable section rows.")
    return statuses, as_of


def _http_get(url: str, timeout: float = 15.0) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


class CsulbScheduleProvider:
    """Live availability for watched sections, looked up by class number."""

    source_name = "CSULB Schedule of Classes"

    def __init__(
        self,
        subject_for: Callable[[str], str],
        term: str = DEFAULT_TERM,
        fetch: Callable[[str], str] | None = None,
        cache_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.subject_for = subject_for
        self.term = term
        self.fetch = fetch or _http_get
        self.cache_seconds = cache_seconds
        self.clock = clock
        # The public page needs no login, so the source starts connected.
        self.session = "Connected"
        # Kept for compatibility with the demo controls; live checks ignore it.
        self.staged: dict[str, str] = {}
        # System-health switches (UC16): no network, or force one section's lookup to fail.
        self.offline = False
        self.failing: set[str] = set()
        self.last_result: dict[str, AvailabilityResult] = {}
        self._pages: dict[str, tuple[float, dict[str, str], str]] = {}

    def _subject_page(self, subject: str):
        url = subject_url(subject, self.term)
        cached = self._pages.get(url)
        if cached and self.clock() - cached[0] < self.cache_seconds:
            return url, cached[1], cached[2]
        try:
            html = self.fetch(url)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise SectionNotFound(f"Section lookup failed: no {self.term.replace('_', ' ')} schedule page for subject {subject}.") from error
            raise ScheduleUnavailable(f"Section lookup failed: CSULB schedule returned HTTP {error.code}. Will retry.") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ScheduleUnavailable(f"Section lookup failed: CSULB schedule is unreachable ({error}). Will retry.") from error
        statuses, as_of = parse_subject_page(html)
        self._pages[url] = (self.clock(), statuses, as_of)
        return url, statuses, as_of

    def lookup(self, section_id: str) -> AvailabilityResult:
        if self.session != "Connected":
            raise SessionExpired("Monitoring session expired. Reconnect to resume checks.")
        class_number = str(section_id).strip()
        if self.offline:
            raise ScheduleUnavailable("Network offline: no internet connection. Last known results are kept.")
        if class_number in self.failing:
            raise SectionNotFound(f"Section lookup failed: class {class_number} could not be checked.")
        try:
            subject = self.subject_for(class_number)
        except Exception as error:
            raise SectionNotFound(f"Section lookup failed: class {class_number} is not in the course catalog.") from error
        url, statuses, as_of = self._subject_page(subject)
        if class_number not in statuses:
            raise SectionNotFound(f"Section lookup failed: class {class_number} was not found on the {subject} schedule page.")
        result = AvailabilityResult(class_number, statuses[class_number], subject, as_of, url)
        self.last_result[class_number] = result
        return result

    def availability(self, section_id: str) -> str:
        return self.lookup(section_id).status

    def clear_cache(self) -> None:
        self._pages.clear()


def subject_from_course(course: str) -> str:
    """'CECS 323' -> 'CECS', 'C E 205' -> 'C E'."""
    parts = course.strip().split()
    if len(parts) < 2:
        raise MonitoringError(f"Cannot read a subject from course {course!r}")
    return " ".join(parts[:-1])
