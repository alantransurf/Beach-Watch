"""UC5 Multi-Platform Notifications for BeachWatch (desktop + email channels).

Author: Sena Matsuzoe

What this module does (SRS UC5 / FR-05):
  * Builds one alert per availability change that names the course, section,
    class number, previous status, new status and detection time.
  * Sends the alert through every channel the student enabled:
      - Desktop: a native Windows toast notification.
      - Email:   an SMTP email to the signed-in account's address.
  * Skips duplicate alerts when the section's status has not changed since
    the last alert (UC5 "Other Management Information").
  * Records the result of every channel, including failures, so the
    Monitoring & System Health Dashboard (UC16) can display them.

Email settings are read from the .env file (never commit real values):
    SMTP_HOST=smtp.gmail.com
    SMTP_PORT=587
    SMTP_USERNAME=your.address@gmail.com
    SMTP_PASSWORD=<Gmail app password>
    SMTP_FROM=your.address@gmail.com        (optional, defaults to SMTP_USERNAME)
    NOTIFY_EMAIL_TO=someone@example.com     (optional, defaults to the account email)
"""
from __future__ import annotations

import os
import smtplib
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage

try:  # Keep .env support consistent with auth_service.py.
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover - dotenv is in requirements-uc0.txt
    pass

DESKTOP = "Desktop"
EMAIL = "Email"


@dataclass(frozen=True)
class Alert:
    """One alert-worthy availability change for a watched section."""

    class_number: str
    course: str
    section_number: str
    title: str
    before: str
    after: str
    detected_at: datetime

    @property
    def subject(self) -> str:
        return f"BeachWatch: {self.course} Sec {self.section_number} is now {self.after}"

    @property
    def body(self) -> str:
        detected = self.detected_at.strftime("%b %d, %Y %I:%M:%S %p")
        lines = [
            f"{self.course} - {self.title}" if self.title else self.course,
            f"Section {self.section_number} (class #{self.class_number})",
            f"Availability changed: {self.before} -> {self.after}",
            f"Detected: {detected}",
        ]
        return "\n".join(lines)

    @property
    def short_text(self) -> str:
        return f"Sec {self.section_number} (#{self.class_number}): {self.before} -> {self.after}"


@dataclass
class ChannelResult:
    channel: str
    ok: bool
    detail: str = ""


@dataclass
class DeliveryReport:
    alert: Alert
    results: list[ChannelResult] = field(default_factory=list)
    skipped_duplicate: bool = False

    @property
    def delivered(self) -> bool:
        return any(result.ok for result in self.results)

    @property
    def failures(self) -> list[ChannelResult]:
        return [result for result in self.results if not result.ok]

    def summary(self) -> str:
        if self.skipped_duplicate:
            return "Skipped (duplicate)"
        if not self.results:
            return "No channel enabled"
        return " · ".join(
            f"{result.channel} {'OK' if result.ok else 'FAILED'}" for result in self.results
        )


def alert_from_section(section, before: str, after: str,
                       detected_at: datetime | None = None) -> Alert:
    """Build an Alert from the dashboard's Section dataclass."""
    return Alert(
        class_number=str(getattr(section, "class_number", "")),
        course=str(getattr(section, "course", "")),
        section_number=str(getattr(section, "number", "")),
        title=str(getattr(section, "title", "")),
        before=str(before),
        after=str(after),
        detected_at=detected_at or datetime.now().astimezone(),
    )


class DesktopNotifier:
    """Native Windows toast notification using Windows PowerShell (no extra packages)."""

    # Windows PowerShell's registered AppUserModelID; lets an unpackaged
    # Python app show a toast in the Windows notification center.
    APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
    _SCRIPT = (
        "$ErrorActionPreference='Stop';"
        "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,"
        "ContentType=WindowsRuntime] > $null;"
        "$xml=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$text=$xml.GetElementsByTagName('text');"
        "$text.Item(0).AppendChild($xml.CreateTextNode($env:BW_TOAST_TITLE)) > $null;"
        "$text.Item(1).AppendChild($xml.CreateTextNode($env:BW_TOAST_BODY)) > $null;"
        "$toast=[Windows.UI.Notifications.ToastNotification]::new($xml);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "$env:BW_TOAST_APP).Show($toast)"
    )

    def available(self) -> bool:
        return os.name == "nt"

    def send(self, alert: Alert) -> ChannelResult:
        if not self.available():
            return ChannelResult(DESKTOP, False, "Desktop toasts require Windows.")
        # Title/body are passed through environment variables, never pasted
        # into the script text, so course data cannot inject PowerShell code.
        env = dict(os.environ,
                   BW_TOAST_TITLE=alert.subject.replace("BeachWatch: ", "BeachWatch · "),
                   BW_TOAST_BODY=alert.short_text + "\nDetected " +
                   alert.detected_at.strftime("%I:%M:%S %p"),
                   BW_TOAST_APP=self.APP_ID)
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-Command", self._SCRIPT],
                env=env, capture_output=True, text=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return ChannelResult(DESKTOP, False, f"{type(error).__name__}: {error}")
        if completed.returncode != 0:
            message = (completed.stderr or completed.stdout or "").strip().splitlines()
            return ChannelResult(DESKTOP, False, message[0] if message else
                                 f"PowerShell exited with {completed.returncode}")
        return ChannelResult(DESKTOP, True, "Windows toast shown")


class EmailNotifier:
    """SMTP email channel (STARTTLS). Configured from environment variables."""

    def __init__(self) -> None:
        self.host = os.getenv("SMTP_HOST", "").strip()
        self.port = int(os.getenv("SMTP_PORT", "587") or 587)
        self.username = os.getenv("SMTP_USERNAME", "").strip()
        self.password = os.getenv("SMTP_PASSWORD", "")
        self.sender = os.getenv("SMTP_FROM", "").strip() or self.username
        self.override_to = os.getenv("NOTIFY_EMAIL_TO", "").strip()

    def configured(self) -> bool:
        return bool(self.host and self.username and self.password and self.sender)

    def recipient(self, account_email: str | None) -> str:
        return self.override_to or (account_email or "").strip()

    def send(self, alert: Alert, account_email: str | None) -> ChannelResult:
        if not self.configured():
            return ChannelResult(EMAIL, False,
                                 "Email is not configured (set SMTP_* in .env).")
        to_address = self.recipient(account_email)
        if not to_address:
            return ChannelResult(EMAIL, False, "No recipient email address.")
        message = EmailMessage()
        message["Subject"] = alert.subject
        message["From"] = self.sender
        message["To"] = to_address
        message.set_content(
            alert.body
            + "\n\nYou are receiving this because email alerts are enabled in "
              "BeachWatch > System Health > Account monitoring preferences."
        )
        try:
            with smtplib.SMTP(self.host, self.port, timeout=20) as smtp:
                smtp.starttls()
                smtp.login(self.username, self.password)
                smtp.send_message(message)
        except (OSError, smtplib.SMTPException) as error:
            return ChannelResult(EMAIL, False, f"{type(error).__name__}: {error}")
        return ChannelResult(EMAIL, True, f"Sent to {to_address}")


class NotificationDispatcher:
    """Routes alerts to the enabled channels and remembers results for UC16."""

    def __init__(self, desktop: DesktopNotifier | None = None,
                 email: EmailNotifier | None = None) -> None:
        self.desktop = desktop or DesktopNotifier()
        self.email = email or EmailNotifier()
        self._last_alerted_status: dict[str, str] = {}
        self._lock = threading.Lock()
        self.last_success: tuple[datetime, str] | None = None
        self.last_failure: tuple[datetime, str] | None = None
        self.failure_count = 0

    def is_duplicate(self, alert: Alert) -> bool:
        with self._lock:
            return self._last_alerted_status.get(alert.class_number) == alert.after

    def dispatch(self, alert: Alert, *, desktop_enabled: bool, email_enabled: bool,
                 account_email: str | None = None, force: bool = False) -> DeliveryReport:
        """Send one alert. Set force=True for a manual test alert."""
        report = DeliveryReport(alert)
        if not force and self.is_duplicate(alert):
            report.skipped_duplicate = True
            return report
        if desktop_enabled:
            report.results.append(self.desktop.send(alert))
        if email_enabled:
            report.results.append(self.email.send(alert, account_email))
        with self._lock:
            if report.delivered:
                self._last_alerted_status[alert.class_number] = alert.after
            now = datetime.now().astimezone()
            for result in report.results:
                if result.ok:
                    self.last_success = (now, f"{result.channel}: {result.detail}")
                else:
                    self.failure_count += 1
                    self.last_failure = (now, f"{result.channel}: {result.detail}")
        return report

    def channel_status(self, *, desktop_enabled: bool, email_enabled: bool,
                       account_email: str | None = None) -> str:
        """One-line status of each channel for the System Health dashboard."""
        if not desktop_enabled:
            desktop = "Off"
        elif self.desktop.available():
            desktop = "On"
        else:
            desktop = "On, unavailable on this OS"
        if not email_enabled:
            email = "Off"
        elif not self.email.configured():
            email = "On, NOT configured (SMTP settings missing)"
        else:
            email = f"On → {self.email.recipient(account_email) or 'no recipient'}"
        return f"Desktop alerts · {desktop}     |     Email alerts · {email}"
