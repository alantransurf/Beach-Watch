"""UC16 Monitoring & System Health.

UC16 (SRS FR-16): for every watched section the dashboard shows the latest
observed status, the last successful check, whether that result is current or
stale, failures, and the recovery action the student should take. A failed
check never replaces the last observed status with a guess.

Status checks currently run against sample data (DemoProvider); the real
MyCSULB availability lookup belongs to UC2 and plugs into the same Monitor.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

# A result older than STALE_FACTOR x the check interval is shown as stale.
STALE_FACTOR = 3

SESSION_ERROR_PREFIX = "Session expired"
NETWORK_ERROR_PREFIX = "Network offline"
LOOKUP_ERROR_PREFIX = "Section lookup failed"

ACTION_NONE = "None needed"
ACTION_START = "Start monitoring"
ACTION_RECONNECT = "Reconnect session"
ACTION_RETRY = "Retry check"
ACTION_WAIT_NETWORK = "Retry when back online"
ACTION_CONNECT = "Connect MyCSULB"

# UC1 MyCSULB session states shown on the System Health dashboard.
MYCSULB_CONNECTED = "Connected"
MYCSULB_LOGIN = "Login in progress"
MYCSULB_DISCONNECTED = "Disconnected"
MYCSULB_EXPIRED = "Expired"


class NetworkOffline(Exception):
    """The computer cannot reach the network, so no check could run."""


class LookupFailed(Exception):
    """One section could not be looked up; other sections may still work."""


def _parse(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


# ----------------------------------------------------------------- UC16 health
def classify_error(error_text):
    text = error_text or ""
    if text.startswith(SESSION_ERROR_PREFIX) or "session expired" in text.lower():
        return "session"
    if text.startswith(NETWORK_ERROR_PREFIX):
        return "network"
    return "lookup"


def mycsulb_session_state(connected, login_pending=False, was_connected=False):
    """UC16 <- UC1: the real MyCSULB session state.

    `connected` comes from MyCSULBAuth.is_connected() (the Chromium page is still on
    the signed-in Student Center). A session that was connected and no longer is has
    expired (signed out, timed out or the browser closed); one never connected is
    Disconnected.
    """
    if connected:
        return MYCSULB_CONNECTED
    if login_pending:
        return MYCSULB_LOGIN
    if was_connected:
        return MYCSULB_EXPIRED
    return MYCSULB_DISCONNECTED


def section_health(db, section_id, *, now=None, interval_seconds=30, monitoring_active=False,
                   session_state="Connected", online=True, mycsulb_state=None):
    """Health of one watched section for the System Health table.

    Returns a dict with: observed (last successful status or None), last_ok
    (ISO time or None), state (Current / Stale / Not checked yet / Lookup failed
    / Offline / Session expired), detail and action (the recovery action).
    """
    now = now or datetime.now().astimezone()
    ok = db.execute(
        "select at, status from checks where section = ? and error is null order by id desc limit 1",
        (section_id,),
    ).fetchone()
    last = db.execute(
        "select at, status, error from checks where section = ? order by id desc limit 1",
        (section_id,),
    ).fetchone()
    result = {"observed": ok[1] if ok else None, "last_ok": ok[0] if ok else None,
              "state": "Current", "detail": "", "action": ACTION_NONE}

    if session_state == "Expired" or mycsulb_state == MYCSULB_EXPIRED:
        result.update(state="Session expired",
                      detail="MyCSULB session ended. Checks are paused until you reconnect.",
                      action=ACTION_RECONNECT)
        return result
    if mycsulb_state in (MYCSULB_DISCONNECTED, MYCSULB_LOGIN):
        result.update(state="MyCSULB not connected",
                      detail="Checks run only while your MyCSULB session is connected.",
                      action=ACTION_CONNECT)
        return result
    if not online:
        result.update(state="Offline", detail="Showing the last known result.",
                      action=ACTION_WAIT_NETWORK)
        return result
    if last is None:
        result.update(state="Not checked yet", detail="No check has run for this section.",
                      action=ACTION_START if not monitoring_active else ACTION_RETRY)
        return result
    if last[2]:
        kind = classify_error(last[2])
        if kind == "session":
            result.update(state="Session expired", detail=last[2], action=ACTION_RECONNECT)
        elif kind == "network":
            result.update(state="Offline", detail="Showing the last known result.",
                          action=ACTION_WAIT_NETWORK)
        else:
            result.update(state="Lookup failed", detail=last[2], action=ACTION_RETRY)
        return result

    checked_at = _parse(last[0])
    limit = max(1, int(interval_seconds)) * STALE_FACTOR
    if checked_at is None or (now - checked_at).total_seconds() > limit:
        result.update(state="Stale", detail=f"Last result is older than {limit} seconds.",
                      action=ACTION_RETRY if monitoring_active else ACTION_START)
    return result


def summarize(healths):
    """Counts for the overview line: current, stale, failing sections."""
    counts = {"Current": 0, "Stale": 0, "Failing": 0, "Not checked": 0}
    for health in healths:
        state = health["state"]
        if state == "Current":
            counts["Current"] += 1
        elif state == "Stale":
            counts["Stale"] += 1
        elif state == "Not checked yet":
            counts["Not checked"] += 1
        else:
            counts["Failing"] += 1
    return counts


class ConnectivityMonitor:
    """Tracks whether this computer is online without blocking the UI.

    check_async() probes the Supabase host (or a public DNS server) in a
    background thread at most once every `min_gap` seconds. `simulated_offline`
    lets the demo show the offline state on purpose.
    """

    def __init__(self, host=None, port=443, timeout=3.0, min_gap=15.0, probe=None):
        if host is None:
            host = urlparse(os.getenv("SUPABASE_URL", "")).hostname or "1.1.1.1"
        self.host, self.port, self.timeout, self.min_gap = host, port, timeout, min_gap
        self._probe = probe or self._socket_probe
        self.online: bool | None = None  # None = not checked yet
        self.simulated_offline = False
        self._last_probe = 0.0
        self._running = False
        self._lock = threading.Lock()

    def _socket_probe(self):
        with socket.create_connection((self.host, self.port), timeout=self.timeout):
            return True

    def check_now(self):
        try:
            self.online = bool(self._probe())
        except OSError:
            self.online = False
        self._last_probe = time.monotonic()
        return self.online

    def check_async(self):
        with self._lock:
            if self._running or time.monotonic() - self._last_probe < self.min_gap:
                return
            self._running = True

        def work():
            try:
                self.check_now()
            finally:
                with self._lock:
                    self._running = False

        threading.Thread(target=work, name="beachwatch-connectivity", daemon=True).start()

    @property
    def is_online(self):
        if self.simulated_offline:
            return False
        return self.online is not False

    def label(self):
        if self.simulated_offline:
            return "Offline (simulated)"
        if self.online is None:
            return "Checking…"
        return "Online" if self.online else "Offline"
