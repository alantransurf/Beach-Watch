"""UC5 Multi-Platform Notifications for BeachWatch.

Author: Sena Matsuzoe

What this module does (SRS UC5 / FR-05):
  * Builds one alert per availability change that names the course, section,
    class number, previous status, new status and detection time.
  * Sends the alert through every channel the student enabled
    (SRS UC5 "Channels to Actors"):
      - Desktop: a native Windows toast notification.
      - Alarm:   a persistent audible alarm that repeats until the student
                 presses "Stop alarm" (or a safety limit is reached).
      - Email:   an SMTP email to the signed-in account's address.
      - Push:    a mobile push notification through ntfy (https://ntfy.sh);
                 the student installs the free ntfy app and subscribes to
                 their own topic, shown on System Health. Every BeachWatch
                 account gets a different random topic (saved to the account),
                 so alerts never go to another student's phone.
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
    NOTIFY_EMAIL_TO=someone@example.com     (optional developer fallback)
The student normally picks the alert address inside the app (System Health >
"Send email alerts to"); it is saved to their BeachWatch account.

Optional mobile push server settings (.env):
    NTFY_SERVER=https://ntfy.sh             (optional)
    NTFY_TOKEN=<access token>               (optional, for a protected server)
There is deliberately no shared topic setting: the topic belongs to the account.

The alarm and push on/off switches are device settings, saved on this computer
in ~/.beachwatch/notification_settings.json (the Supabase account keeps the
desktop/email switches).
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

try:  # Keep .env support consistent with auth_service.py.
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover - dotenv is in requirements-uc0.txt
    pass

DESKTOP = "Desktop"
ALARM = "Alarm"
EMAIL = "Email"
PUSH = "Push"

LOCAL_SETTINGS_PATH = Path.home() / ".beachwatch" / "notification_settings.json"
LOCAL_DEFAULTS = {"notify_alarm": False, "notify_push": False}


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
        # The address saved in the student's account wins; NOTIFY_EMAIL_TO in
        # .env is only a developer fallback when no address is passed.
        return (account_email or "").strip() or self.override_to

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


class AlarmNotifier:
    """Persistent audible alarm (SRS UC5): repeats until dismissed.

    The sound plays on a background thread. ``dismiss()`` stops it; a safety
    limit (``max_seconds``) stops it too, so a forgotten alarm cannot ring forever.
    """

    def __init__(self, beep=None, interval: float = 1.2, max_seconds: float = 300) -> None:
        self._beep = beep
        self.interval = interval
        self.max_seconds = max_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False

    def available(self) -> bool:
        return self._beep is not None or os.name == "nt"

    @property
    def ringing(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _play_once(self) -> None:
        if self._beep is not None:
            self._beep()
            return
        import winsound  # Windows only; available() guards this

        winsound.Beep(880, 350)
        winsound.Beep(660, 350)

    def _ring(self, stop: threading.Event) -> None:
        deadline = time.monotonic() + self.max_seconds
        stop.wait(self.interval)  # send() already played the first sound
        while not stop.is_set() and time.monotonic() < deadline:
            try:
                self._play_once()
            except Exception:  # a broken sound device must not crash the app
                break
            stop.wait(self.interval)

    def send(self, alert: Alert) -> ChannelResult:
        if not self.available():
            return ChannelResult(ALARM, False, "Audible alarm requires Windows.")
        if self._closed:
            return ChannelResult(ALARM, False, "Signed out; alarm not started.")
        if self.ringing:
            return ChannelResult(ALARM, True, "Alarm already ringing")
        try:
            self._play_once()  # prove the sound works before reporting OK
        except Exception as error:
            return ChannelResult(ALARM, False, f"Could not play sound: {error}")
        with self._lock:
            if self._closed:
                return ChannelResult(ALARM, False, "Signed out; alarm not started.")
            if self.ringing:
                return ChannelResult(ALARM, True, "Alarm already ringing")
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._ring, args=(self._stop,), daemon=True)
            self._thread.start()
        return ChannelResult(ALARM, True, "Alarm ringing until dismissed")

    def shutdown(self) -> None:
        """Stop the alarm for good (sign-out): a late alert cannot restart it."""
        self._closed = True
        self.dismiss()

    def dismiss(self) -> bool:
        """Stop the alarm. Returns True if it was ringing."""
        with self._lock:
            was_ringing = self.ringing
            self._stop.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=2)
        return was_ringing


class PushNotifier:
    """Mobile push channel using ntfy's HTTP publish API (no account needed)."""

    TOPIC_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

    def __init__(self) -> None:
        self.server = (os.getenv("NTFY_SERVER", "").strip() or "https://ntfy.sh").rstrip("/")
        self.token = os.getenv("NTFY_TOKEN", "").strip()

    def configured(self, topic: str | None = None) -> bool:
        return bool(self.TOPIC_PATTERN.match(topic or "")) and self.server.startswith("https://")

    @staticmethod
    def masked_topic(topic: str | None = None) -> str:
        topic = topic or ""
        if len(topic) <= 6:
            return "***"
        return topic[:3] + "…" + topic[-2:]

    def send(self, alert: Alert, topic: str | None = None) -> ChannelResult:
        topic = (topic or "").strip()
        if not topic:
            return ChannelResult(PUSH, False,
                                 "No push topic for this account (sign in to get one).")
        if not self.configured(topic):
            return ChannelResult(PUSH, False,
                                 "The push topic must be 1-64 letters, digits, - or _, "
                                 "and NTFY_SERVER must use https.")
        import requests  # already a project dependency (requirements-uc0.txt)

        # HTTP headers must be plain ASCII; the body carries the full UTF-8 text.
        title = alert.subject.encode("ascii", "replace").decode("ascii")
        headers = {"Title": title, "Priority": "high", "Tags": "bell"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = requests.post(f"{self.server}/{topic}",
                                     data=alert.body.encode("utf-8"),
                                     headers=headers, timeout=15)
        except requests.RequestException as error:
            return ChannelResult(PUSH, False, f"{type(error).__name__}: {error}")
        if response.status_code >= 400:
            return ChannelResult(PUSH, False, f"ntfy returned HTTP {response.status_code}")
        return ChannelResult(PUSH, True, f"Sent to ntfy topic {self.masked_topic(topic)}")


def load_local_channel_settings(path: Path | None = None) -> dict:
    """Read the alarm/push switches saved on this computer (defaults: off)."""
    path = path or LOCAL_SETTINGS_PATH
    settings = dict(LOCAL_DEFAULTS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return settings
    if isinstance(data, dict):
        for key in LOCAL_DEFAULTS:
            if isinstance(data.get(key), bool):
                settings[key] = data[key]
    return settings


def save_local_channel_settings(values: dict, path: Path | None = None) -> dict:
    """Save the alarm/push switches, then read them back to verify."""
    path = path or LOCAL_SETTINGS_PATH
    clean = {key: bool(values.get(key, False)) for key in LOCAL_DEFAULTS}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    saved = load_local_channel_settings(path)
    if saved != clean:
        raise OSError(f"Could not verify saved notification settings in {path}")
    return saved


class NotificationDispatcher:
    """Routes alerts to the enabled channels and remembers results for UC16."""

    def __init__(self, desktop: DesktopNotifier | None = None,
                 email: EmailNotifier | None = None,
                 alarm: AlarmNotifier | None = None,
                 push: PushNotifier | None = None) -> None:
        self.desktop = desktop or DesktopNotifier()
        self.email = email or EmailNotifier()
        self.alarm = alarm or AlarmNotifier()
        self.push = push or PushNotifier()
        self._last_alerted_status: dict[str, str] = {}
        self._lock = threading.Lock()
        self.last_success: tuple[datetime, str] | None = None
        self.last_failure: tuple[datetime, str] | None = None
        self.failure_count = 0

    def is_duplicate(self, alert: Alert) -> bool:
        with self._lock:
            return self._last_alerted_status.get(alert.class_number) == alert.after

    def dispatch(self, alert: Alert, *, desktop_enabled: bool, email_enabled: bool,
                 alarm_enabled: bool = False, push_enabled: bool = False,
                 account_email: str | None = None, push_topic: str | None = None,
                 force: bool = False) -> DeliveryReport:
        """Send one alert. Set force=True for a manual test alert."""
        report = DeliveryReport(alert)
        if not force and self.is_duplicate(alert):
            report.skipped_duplicate = True
            return report
        if desktop_enabled:
            report.results.append(self.desktop.send(alert))
        if alarm_enabled:
            report.results.append(self.alarm.send(alert))
        if email_enabled:
            report.results.append(self.email.send(alert, account_email))
        if push_enabled:
            report.results.append(self.push.send(alert, push_topic))
        with self._lock:
            # A manual test alert must never suppress the real alert later.
            if report.delivered and not force:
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
                       alarm_enabled: bool = False, push_enabled: bool = False,
                       account_email: str | None = None, push_topic: str | None = None) -> str:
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
        if not alarm_enabled:
            alarm = "Off"
        elif not self.alarm.available():
            alarm = "On, unavailable on this OS"
        else:
            alarm = "RINGING" if self.alarm.ringing else "On"
        if not push_enabled:
            push = "Off"
        elif not self.push.configured(push_topic):
            push = "On, NOT configured (no topic for this account)"
        else:
            push = f"On → your ntfy topic {self.push.masked_topic(push_topic)}"
        return (f"Desktop alerts · {desktop}     |     Email alerts · {email}\n"
                f"Audible alarm · {alarm}     |     Mobile push · {push}")
