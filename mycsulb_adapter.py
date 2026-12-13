"""UC3 adapter boundary for the authenticated CSULB Student Center.

The live availability extraction is deliberately not implemented until the
actual signed-in class-search/section page can be inspected. No guessed selectors,
private API endpoints, or fabricated seat statuses are used here.
"""
from __future__ import annotations

from auth_manager import MyCSULBAuth
from csulb_schedule import AvailabilityResult


class MyCSULBAvailabilityProvider:
    def __init__(self, auth: MyCSULBAuth, student_center_url: str | None = None):
        self.auth = auth
        self.student_center_url = student_center_url
        self._pw = None
        self._context = None
        self._page = None

    def connect(self, headless: bool = True):
        self._pw, self._context, self._page = self.auth.open_authenticated(headless=headless)
        if self.student_center_url:
            self._page.goto(self.student_center_url, wait_until="domcontentloaded", timeout=60000)
        return self._page

    def get_availability(self, section_id: str) -> AvailabilityResult:
        if self._page is None:
            self.connect(headless=True)
        raise NotImplementedError(
            "Live section extraction is not configured. We need to inspect the signed-in "
            "Student Center page that displays class-section availability before implementing it."
        )

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._page = None
