"""UC1 diagnostic authentication test for BeachWatch.

Uses the official visible CSULB/Microsoft sign-in flow. It does not read,
export, or manipulate passwords, MFA codes, cookies, or authentication tokens.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright

DEFAULT_STUDENT_CENTER_URL = (
    "https://cmsweb.cms.csulb.edu/psc/CLBPRD/EMPLOYEE/SA/c/"
    "SA_LEARNER_SERVICES.SSR_SSENRL_CART.GBL"
    "?Page=SSR_SSENRL_CART&Action=A&ACAD_CAREER=UGRD"
    "&ENRL_REQUEST_ID=&INSTITUTION=LBCMP&STRM=2272"
)
DEFAULT_PROFILE = Path.home() / ".beachwatch" / "mycsulb_chromium_profile"
STUDENT_CENTER_HOST = "cmsweb.cms.csulb.edu"
STUDENT_CENTER_MARKER = "SSR_SSENRL_CART"


class AuthenticationError(RuntimeError):
    """Raised when a usable Enrollment Cart page cannot be verified."""


class MyCSULBAuth:
    def __init__(
        self,
        start_url: Optional[str] = None,
        profile_dir: Path = DEFAULT_PROFILE,
    ) -> None:
        self.start_url = start_url or os.getenv("MYCSULB_URL", DEFAULT_STUDENT_CENTER_URL)
        self.profile_dir = Path(profile_dir).expanduser()
        self._playwright: Optional[Playwright] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None

    @staticmethod
    def _is_open(page: Page) -> bool:
        try:
            return not page.is_closed()
        except Exception:
            return False

    @staticmethod
    def _safe_url(page: Page) -> str:
        """Return URL without query string or fragment (which may contain SAML data)."""
        try:
            parsed = urlparse(page.url)
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        except Exception:
            return "<unavailable>"

    @staticmethod
    def _host(page: Page) -> str:
        try:
            return (urlparse(page.url).hostname or "").lower()
        except Exception:
            return ""

    @classmethod
    def _page_evidence(cls, page: Page) -> dict:
        evidence = {
            "open": cls._is_open(page),
            "url": cls._safe_url(page),
            "host": cls._host(page),
            "title": "<unavailable>",
            "data_gh_page": None,
            "data_subpage": None,
        }
        if not evidence["open"]:
            return evidence
        try:
            evidence["title"] = page.title()
        except Exception:
            pass
        try:
            evidence["data_gh_page"] = page.locator("body").get_attribute("data-gh-page", timeout=1500)
            evidence["data_subpage"] = page.locator("body").get_attribute("data-subpage", timeout=1500)
        except Exception:
            pass
        return evidence

    @classmethod
    def _is_enrollment_cart(cls, page: Page) -> bool:
        """Verify the requested CSULB enrollment-cart page, not the Student Center home."""
        if not cls._is_open(page):
            return False
        evidence = cls._page_evidence(page)
        try:
            parsed = urlparse(page.url)
            page_name = parsed.query.lower()
        except Exception:
            page_name = ""
        return (
            evidence["host"] == STUDENT_CENTER_HOST
            and (
                evidence["data_gh_page"] == STUDENT_CENTER_MARKER
                or "page=ssr_ssenrl_cart" in page_name
                or "ssr_ssenrl_cart.gbl" in evidence["url"].lower()
            )
        )

    # Backwards-compatible alias for callers from the earlier demo.
    _is_student_center = _is_enrollment_cart

    def _open_pages(self) -> list[Page]:
        if self.context is None:
            return []
        try:
            return [page for page in self.context.pages if self._is_open(page)]
        except Exception:
            return []

    def print_diagnostics(self) -> None:
        pages = self._open_pages()
        print(f"\nPlaywright reports {len(pages)} open page(s).")
        for index, page in enumerate(pages, start=1):
            print(f"\n--- Page {index} ---")
            evidence = self._page_evidence(page)
            print("Open:", evidence["open"])
            print("URL (query removed):", evidence["url"])
            print("Host:", evidence["host"])
            print("Title:", evidence["title"])
            print("body[data-gh-page]:", evidence["data_gh_page"])
            print("body[data-subpage]:", evidence["data_subpage"])
            try:
                frames = page.frames
                print("Frame count:", len(frames))
                for frame_index, frame in enumerate(frames):
                    try:
                        parsed = urlparse(frame.url)
                        frame_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                        print(f"  Frame {frame_index}: {frame_url}")
                    except Exception:
                        print(f"  Frame {frame_index}: <unavailable>")
            except Exception:
                print("Frame details unavailable.")

    def open_for_login(self) -> Page:
        """Open the persistent visible Chromium session without blocking the Tkinter UI."""
        if self.context is not None:
            raise RuntimeError("A BeachWatch browser session is already running.")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        try:
            self.context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=False,
            )
            pages = self.context.pages
            self.page = pages[0] if pages else self.context.new_page()
            self.page.goto(self.start_url, wait_until="domcontentloaded", timeout=60000)
            return self.page
        except Exception:
            # Leave any partially opened browser available for diagnosis.
            raise

    def verify_enrollment_cart(self) -> Page:
        """Verify the currently open tab after the user finishes CSULB login."""
        for candidate in self._open_pages():
            if self._is_enrollment_cart(candidate):
                self.page = candidate
                return candidate
        self.print_diagnostics()
        raise AuthenticationError(
            "The Enrollment Cart page could not be verified. Make sure login finished "
            "and the browser is displaying the CSULB Enrollment Cart."
        )

    def connect_interactive(
        self,
        redirect_timeout_seconds: int = 10,
        minimize_after_login: bool = False,
    ) -> Page:
        """Open visible Chromium, let the user sign in, then verify the same tab."""
        if self.context is not None:
            raise RuntimeError("A BeachWatch browser session is already running.")

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        try:
            self.context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=False,
            )
            pages = self.context.pages
            self.page = pages[0] if pages else self.context.new_page()
            self.page.goto(self.start_url, wait_until="domcontentloaded", timeout=60000)

            print("\nComplete the official CSULB/Microsoft sign-in in Chromium.")
            print("Approve MFA yourself and wait until the Enrollment Cart page is visible.")
            print("This test will use the same tab; it will not open another tab.")
            input("\nWhen the Enrollment Cart page is visible, press Enter here...")

            timeout = max(1, int(redirect_timeout_seconds))
            print(f"\nChecking the current Playwright page(s) for up to {timeout} seconds...")
            deadline = time.monotonic() + timeout
            verified_page = None

            while time.monotonic() < deadline:
                # Inspect every tab in the same persistent context, including the original tab.
                for candidate in self._open_pages():
                    if self._is_student_center(candidate):
                        verified_page = candidate
                        break
                if verified_page is not None:
                    break
                time.sleep(0.5)

            if verified_page is None:
                print("\nEnrollment Cart verification did not pass.")
                print("Diagnostic information from Playwright follows:")
                self.print_diagnostics()
                raise AuthenticationError(
                    "Playwright could not verify the CSULB Enrollment Cart page. "
                    "The browser is being left open for inspection."
                )

            self.page = verified_page
            evidence = self._page_evidence(self.page)
            print("\nUC1 VERIFIED")
            print("URL:", evidence["url"])
            print("Title:", evidence["title"])
            print("Page marker:", evidence["data_gh_page"])
            print("Subpage marker:", evidence["data_subpage"])
            print("The browser context is still running and available to UC3.")

            if minimize_after_login:
                self.minimize()
            return self.page

        except Exception:
            # Intentionally do not close the context here. The caller decides when.
            raise

    def get_context(self) -> BrowserContext:
        if self.context is None:
            raise AuthenticationError("No live browser context. Connect MyCSULB first.")
        if not self._open_pages():
            raise AuthenticationError("The browser has no open pages. Reconnect MyCSULB.")
        return self.context

    def get_page(self) -> Page:
        self.get_context()
        pages = self._open_pages()
        for candidate in pages:
            if self._is_student_center(candidate):
                self.page = candidate
                return candidate
        raise AuthenticationError("The live browser is no longer on a verified Enrollment Cart page.")

    def is_connected(self) -> bool:
        try:
            self.get_page()
            return True
        except Exception:
            return False

    def hide_window(self) -> bool:
        """Hide this BeachWatch Chromium window without closing its browser context."""
        if os.name != "nt" or self.context is None:
            return False

        try:
            import ctypes
            from ctypes import wintypes
            import psutil

            def normalize(value: str) -> str:
                return os.path.normcase(os.path.normpath(value.strip().strip('"')))

            profile = normalize(str(self.profile_dir.resolve()))
            owned_pids: set[int] = set()

            # Locate the Chromium browser process using its persistent profile path.
            for proc in psutil.process_iter(["pid", "name", "cmdline"]):
                try:
                    name = (proc.info.get("name") or "").lower()
                    command = " ".join(proc.info.get("cmdline") or [])
                    command_normalized = normalize(command)
                    if "chrome" not in name and "chromium" not in name:
                        continue
                    if profile in command_normalized:
                        owned_pids.add(proc.info["pid"])
                        owned_pids.update(child.pid for child in proc.children(recursive=True))
                except (psutil.Error, OSError, TypeError):
                    continue

            user32 = ctypes.windll.user32
            # ctypes.wintypes does not define WNDENUMPROC on all Python builds.
            # Create the Win32 callback type explicitly (HWND, LPARAM) -> BOOL.
            callback_type = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t
            )
            user32.EnumWindows.argtypes = [callback_type, ctypes.c_ssize_t]
            user32.EnumWindows.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            hidden = False
            matched_windows = []

            @callback_type
            def callback(hwnd, _):
                nonlocal hidden
                if not user32.IsWindowVisible(hwnd):
                    return True

                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value not in owned_pids:
                    return True

                matched_windows.append(pid.value)
                user32.ShowWindow(hwnd, 0)  # SW_HIDE; do not close Chromium.
                if not user32.IsWindowVisible(hwnd):
                    hidden = True
                return True

            user32.EnumWindows(callback, 0)

            # If Chromium's process command line was inaccessible, use the page
            # title as a narrowly-scoped fallback, but only for Chromium windows.
            if not hidden:
                @callback_type
                def title_fallback(hwnd, _):
                    nonlocal hidden
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    length = user32.GetWindowTextLengthW(hwnd)
                    if length <= 0:
                        return True
                    title = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, title, length + 1)
                    window_title = title.value.lower()
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    try:
                        process_name = psutil.Process(pid.value).name().lower()
                    except (psutil.Error, OSError):
                        return True

                    is_chromium = "chrome" in process_name or "chromium" in process_name
                    looks_like_csulb = "csulb" in window_title or "enrollment cart" in window_title
                    if is_chromium and looks_like_csulb:
                        user32.ShowWindow(hwnd, 0)
                        if not user32.IsWindowVisible(hwnd):
                            hidden = True
                    return True

                user32.EnumWindows(title_fallback, 0)

            if not hidden:
                print(
                    "Could not identify a visible BeachWatch Chromium window. "
                    f"Profile-matched process IDs: {sorted(owned_pids)}"
                )
            return hidden

        except Exception as exc:
            print("Could not hide Chromium:", type(exc).__name__, str(exc))
            return False

    def minimize(self) -> bool:
        """Best-effort minimize for Windows; does not close the browser."""
        if os.name != "nt" or self.context is None:
            return False
        try:
            import ctypes
            from ctypes import wintypes
            import psutil

            profile = str(self.profile_dir.resolve()).lower()
            pids: set[int] = set()
            for proc in psutil.process_iter(["pid", "cmdline"]):
                try:
                    command = " ".join(proc.info.get("cmdline") or []).lower()
                    if profile in command:
                        pids.add(proc.info["pid"])
                        pids.update(child.pid for child in proc.children(recursive=True))
                except (psutil.Error, OSError):
                    continue

            user32 = ctypes.windll.user32
            # ctypes.wintypes does not define WNDENUMPROC on all Python builds.
            # Create the Win32 callback type explicitly (HWND, LPARAM) -> BOOL.
            callback_type = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t
            )
            user32.EnumWindows.argtypes = [callback_type, ctypes.c_ssize_t]
            user32.EnumWindows.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            minimized = False

            @callback_type
            def callback(hwnd, _):
                nonlocal minimized
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value in pids and user32.IsWindowVisible(hwnd):
                    user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                    minimized = True
                return True

            user32.EnumWindows(callback, 0)
            return minimized
        except Exception as exc:
            print("Could not minimize Chromium:", type(exc).__name__)
            return False

    def close(self) -> None:
        """Explicitly close the persistent browser when the user chooses."""
        if self.context is not None:
            try:
                self.context.close()
            except Exception:
                pass
            self.context = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        self.page = None
