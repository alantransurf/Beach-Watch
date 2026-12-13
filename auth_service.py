"""BeachWatch Supabase account, watchlist, monitoring-preference and notification service."""
from __future__ import annotations

import os
import re
import secrets
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import keyring
import requests
from dotenv import load_dotenv

load_dotenv()

SERVICE_NAME = "BeachWatch"
REFRESH_TOKEN_ACCOUNT = "supabase_refresh_token"
DEMO_TERM = "DEMO-2026"


class BeachWatchAuthError(RuntimeError):
    pass


class SupabaseAccount:
    def __init__(self) -> None:
        self.url = os.getenv("SUPABASE_URL", "").rstrip("/")
        self.key = os.getenv("SUPABASE_PUBLISHABLE_KEY", "")
        if not self.url or not self.key:
            raise BeachWatchAuthError(
                "Supabase configuration is missing. Set SUPABASE_URL and "
                "SUPABASE_PUBLISHABLE_KEY in the .env file."
            )
        self.session: dict[str, Any] | None = None
        self.user: dict[str, Any] | None = None
        self.http = requests.Session()
        self.http.headers.update({"apikey": self.key, "Content-Type": "application/json"})

    def _request(self, method: str, path: str, *, token: str | None = None,
                 payload: dict | None = None, extra_headers: dict | None = None) -> Any:
        headers = dict(extra_headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = self.http.request(
            method, f"{self.url}{path}", json=payload, headers=headers, timeout=25
        )
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {"message": response.text[:500]}
        if not response.ok:
            message = (body.get("msg") or body.get("message") or
                       body.get("error_description") or body.get("error") or
                       f"HTTP {response.status_code}")
            raise BeachWatchAuthError(str(message))
        return body

    def _access_token(self) -> str:
        if not self.session or not self.user:
            raise BeachWatchAuthError("Sign in before accessing your BeachWatch data.")
        return self.session["access_token"]

    def register(self, display_name: str, email: str, password: str) -> str:
        result = self._request(
            "POST", "/auth/v1/signup",
            payload={"email": email.strip(), "password": password,
                     "data": {"display_name": display_name.strip()}},
        )
        user = result.get("user") or result
        if user.get("id"):
            self._ensure_profile(user["id"], display_name.strip(), result.get("access_token"))
        return "Account created. You can now sign in."

    def login(self, email: str, password: str) -> dict:
        result = self._request(
            "POST", "/auth/v1/token?grant_type=password",
            payload={"email": email.strip(), "password": password},
        )
        if not result.get("access_token") or not result.get("refresh_token"):
            raise BeachWatchAuthError("Sign-in did not return a complete session.")
        self.session = result
        self.user = result.get("user") or {}
        keyring.set_password(SERVICE_NAME, REFRESH_TOKEN_ACCOUNT, result["refresh_token"])
        self._ensure_profile(
            self.user["id"],
            (self.user.get("user_metadata") or {}).get("display_name", ""),
            result["access_token"],
        )
        return self.profile()

    def restore_session(self) -> dict | None:
        refresh = keyring.get_password(SERVICE_NAME, REFRESH_TOKEN_ACCOUNT)
        if not refresh:
            return None
        try:
            result = self._request(
                "POST", "/auth/v1/token?grant_type=refresh_token",
                payload={"refresh_token": refresh},
            )
            self.session = result
            self.user = result.get("user") or {}
            keyring.set_password(SERVICE_NAME, REFRESH_TOKEN_ACCOUNT, result["refresh_token"])
            self._ensure_profile(
                self.user["id"],
                (self.user.get("user_metadata") or {}).get("display_name", ""),
                result["access_token"],
            )
            return self.profile()
        except Exception:
            try:
                keyring.delete_password(SERVICE_NAME, REFRESH_TOKEN_ACCOUNT)
            except keyring.errors.PasswordDeleteError:
                pass
            self.session = None
            self.user = None
            return None

    def _ensure_profile(self, user_id: str, display_name: str, token: str | None) -> None:
        if not token:
            return
        self._request(
            "POST", "/rest/v1/profiles?on_conflict=id",
            token=token,
            payload={"id": user_id, "display_name": display_name or None},
            extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )

    def profile(self) -> dict:
        token = self._access_token()
        user_id = quote(self.user["id"], safe="")
        rows = self._request(
            "GET", f"/rest/v1/profiles?id=eq.{user_id}"
                  "&select=id,display_name,created_at,updated_at",
            token=token,
        )
        if not rows:
            self._ensure_profile(
                self.user["id"],
                (self.user.get("user_metadata") or {}).get("display_name", ""),
                token,
            )
            rows = self._request(
                "GET", f"/rest/v1/profiles?id=eq.{user_id}"
                      "&select=id,display_name,created_at,updated_at",
                token=token,
            )
        return rows[0] if rows else {"id": self.user["id"], "display_name": ""}

    def get_course_catalog(self, semester_id: int = 1) -> list[dict]:
        """Fetch every section for a semester from the Supabase course_sections catalog."""
        token = self._access_token()
        columns = (
            "id,section_nbr,class_nbr,status,semester_id,instructor_name,days,"
            "start_time,end_time,time_display,location,instruction_type,comments,"
            "units,subject,catalog_nbr,title,session,session_type"
        )
        rows: list[dict] = []
        page_size = 1000
        offset = 0
        while True:
            page = self._request(
                "GET",
                "/rest/v1/course_sections?semester_id=eq." + str(int(semester_id))
                + "&select=" + columns
                + "&order=subject.asc,catalog_nbr.asc,section_nbr.asc"
                + f"&limit={page_size}&offset={offset}",
                token=token,
            )
            if not page:
                break
            rows.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        return rows

    def get_course_section_id(self, class_number: str, semester_id: int = 1) -> int | None:
        """Resolve an existing catalog row; never create a duplicate course section."""
        rows = self._request(
            "GET",
            "/rest/v1/course_sections?class_nbr=eq." + quote(str(class_number), safe="")
            + "&semester_id=eq." + str(int(semester_id))
            + "&select=id&limit=1",
            token=self._access_token(),
        )
        return int(rows[0]["id"]) if rows else None

    def _ensure_student(self) -> int:
        token = self._access_token()
        email = (self.user or {}).get("email", "").strip().lower()
        if not email:
            raise BeachWatchAuthError("Your account has no email address.")
        rows = self._request(
            "GET", f"/rest/v1/students?csulb_email=eq.{quote(email, safe='')}"
                   "&select=id&limit=1", token=token,
        )
        if rows:
            return int(rows[0]["id"])
        metadata = (self.user or {}).get("user_metadata") or {}
        display_name = (metadata.get("display_name") or email.split("@")[0]).strip()
        created = self._request(
            "POST", "/rest/v1/students", token=token,
            payload={"full_name": display_name, "csulb_email": email},
            extra_headers={"Prefer": "return=representation"},
        )
        return int(created[0]["id"])

    def _resolve_catalog_section_id(self, section) -> int:
        """Resolve a Spring 2027 catalog row without creating demo course records."""
        # Catalog-backed Section objects already carry the primary key from Supabase.
        database_id = getattr(section, "database_id", None)
        if database_id is not None:
            return int(database_id)

        class_number = str(getattr(section, "class_number", "")).strip()
        if not class_number:
            raise BeachWatchAuthError("The selected course has no class number.")

        section_id = self.get_course_section_id(class_number, semester_id=1)
        if section_id is None:
            raise BeachWatchAuthError(
                f"Class number {class_number} was not found in the Spring 2027 catalog."
            )
        return section_id

    def get_watchlist_class_numbers(self) -> list[str]:
        user_id = quote(self.user["id"], safe="")
        rows = self._request(
            "GET", "/rest/v1/watchlist_entries?user_id=eq." + user_id +
            "&select=course_sections(class_nbr)", token=self._access_token(),
        )
        return sorted({
            str((row.get("course_sections") or {}).get("class_nbr"))
            for row in rows if (row.get("course_sections") or {}).get("class_nbr")
        })

    def add_watchlist_section(self, section) -> None:
        """Save an existing Spring 2027 catalog section to the signed-in user's watchlist."""
        student_id = self._ensure_student()
        section_id = self._resolve_catalog_section_id(section)
        user_id = quote(self.user["id"], safe="")
        token = self._access_token()

        existing = self._request(
            "GET",
            "/rest/v1/watchlist_entries?user_id=eq." + user_id
            + "&section_id=eq." + str(section_id) + "&select=id&limit=1",
            token=token,
        )
        if existing:
            return

        self._request(
            "POST", "/rest/v1/watchlist_entries", token=token,
            payload={
                "student_id": student_id,
                "section_id": section_id,
                "user_id": self.user["id"],
                "auto_enroll_enabled": False,
            },
            extra_headers={"Prefer": "return=minimal"},
        )

    def remove_watchlist_section(self, class_number: str) -> None:
        """Remove this user's watchlist entry for a Spring 2027 catalog class number."""
        user_id = quote(self.user["id"], safe="")
        section_id = self.get_course_section_id(str(class_number), semester_id=1)
        if section_id is None:
            return

        self._request(
            "DELETE",
            "/rest/v1/watchlist_entries?user_id=eq." + user_id
            + "&section_id=eq." + str(section_id),
            token=self._access_token(),
        )

    def get_monitoring_preferences(self) -> dict:
        user_id = quote(self.user["id"], safe="")
        rows = self._request(
            "GET", "/rest/v1/monitoring_preferences?user_id=eq." + user_id +
            "&select=monitoring_enabled,check_interval_seconds,notify_in_app,notify_email",
            token=self._access_token(),
        )
        if rows:
            row = rows[0]
            # Normalize PostgREST values to stable Python types before Tkinter
            # variables/widgets are initialized.
            return {
                "monitoring_enabled": row.get("monitoring_enabled") is True,
                "check_interval_seconds": int(row.get("check_interval_seconds") or 30),
                "notify_in_app": row.get("notify_in_app") is True,
                "notify_email": row.get("notify_email") is True,
            }
        defaults = {
            "user_id": self.user["id"],
            "monitoring_enabled": False,
            "check_interval_seconds": 30,
            "notify_in_app": True,
            "notify_email": False,
        }
        self._request(
            "POST", "/rest/v1/monitoring_preferences?on_conflict=user_id",
            token=self._access_token(), payload=defaults,
            extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )
        return {key: value for key, value in defaults.items() if key != "user_id"}

    def save_monitoring_preferences(self, *, monitoring_enabled: bool,
                                    check_interval_seconds: int,
                                    notify_in_app: bool, notify_email: bool) -> dict:
        """Save preferences, then verify the exact values persisted in Postgres."""
        user_id = quote(self.user["id"], safe="")
        interval = max(30, min(86400, int(check_interval_seconds)))
        payload = {
            "monitoring_enabled": bool(monitoring_enabled),
            "check_interval_seconds": interval,
            "notify_in_app": bool(notify_in_app),
            "notify_email": bool(notify_email),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

        existing = self._request(
            "GET",
            "/rest/v1/monitoring_preferences?user_id=eq." + user_id + "&select=user_id",
            token=self._access_token(),
        )
        if existing:
            self._request(
                "PATCH",
                "/rest/v1/monitoring_preferences?user_id=eq." + user_id,
                token=self._access_token(),
                payload=payload,
                extra_headers={"Prefer": "return=minimal"},
            )
        else:
            insert_payload = {"user_id": self.user["id"], **payload}
            self._request(
                "POST", "/rest/v1/monitoring_preferences",
                token=self._access_token(),
                payload=insert_payload,
                extra_headers={"Prefer": "return=minimal"},
            )

        saved = self.get_monitoring_preferences()
        expected = {
            "monitoring_enabled": payload["monitoring_enabled"],
            "check_interval_seconds": payload["check_interval_seconds"],
            "notify_in_app": payload["notify_in_app"],
            "notify_email": payload["notify_email"],
        }
        actual = {key: saved.get(key) for key in expected}
        if actual != expected:
            raise BeachWatchAuthError(
                "Preference verification failed. The app sent these values to Supabase: "
                f"{expected}. Supabase returned: {actual}. "
                "The settings were NOT confirmed as saved."
            )
        return saved

    # ---- UC5 alert email address (Sena Matsuzoe) -----------------------------
    EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

    def get_notification_email(self) -> str:
        """The address the student chose for email alerts ('' = use account email).

        Stored in the account's Supabase Auth user metadata, so it follows the
        BeachWatch account to any computer without a database schema change.
        """
        if not self.user:
            return ""
        return str((self.user.get("user_metadata") or {}).get("notification_email") or "")

    def _save_user_metadata(self, key: str, value: str) -> str:
        """Write one value to the account's user metadata and verify it by reading back."""
        token = self._access_token()
        updated = self._request("PUT", "/auth/v1/user", token=token,
                                payload={"data": {key: value}})
        fresh = self._request("GET", "/auth/v1/user", token=token)
        self.user = fresh or updated or self.user
        saved = str((self.user.get("user_metadata") or {}).get(key) or "")
        if saved != value:
            raise BeachWatchAuthError(
                f"Verification failed for {key}: sent '{value}', Supabase has '{saved}'.")
        return saved

    def save_notification_email(self, address: str) -> str:
        """Save (or clear with '') the alert email, then read it back from Supabase."""
        address = (address or "").strip()
        if address and (len(address) > 254 or not self.EMAIL_PATTERN.match(address)):
            raise BeachWatchAuthError(f"'{address}' is not a valid email address.")
        return self._save_user_metadata("notification_email", address)

    def get_push_topic(self) -> str:
        """This account's own ntfy topic ('' if none yet)."""
        if not self.user:
            return ""
        return str((self.user.get("user_metadata") or {}).get("push_topic") or "")

    def ensure_push_topic(self, regenerate: bool = False) -> str:
        """Give the account a private, random ntfy topic (once) and save it.

        Every BeachWatch account gets a different topic, so one student's
        alerts never reach another student's phone. regenerate=True replaces
        it (for example if the name was shared by mistake).
        """
        current = self.get_push_topic()
        if current and not regenerate:
            return current
        topic = "beachwatch-" + secrets.token_hex(10)  # 80 random bits
        return self._save_user_metadata("push_topic", topic)

    def add_availability_notification(self, section, before: str, after: str,
                                      delivery: str = "", title_prefix: str = "") -> None:
        """Persist an availability-change alert and its delivery result (UC5).

        Sena Matsuzoe: the previous version called a removed helper
        (_ensure_demo_section), so every notification save failed. It now uses
        the real Spring 2027 catalog row and also stores the channel results.
        """
        token = self._access_token()
        section_id = self._resolve_catalog_section_id(section)
        message = f"Availability changed from {before} to {after}."
        if delivery:
            message += f" Delivery: {delivery}."
        self._request(
            "POST", "/rest/v1/notifications",
            token=token,
            payload={
                "user_id": self.user["id"],
                "course_section_id": section_id,
                "notification_type": "availability",
                "title": f"{title_prefix}{section.name} availability changed",
                "message": message,
            },
            extra_headers={"Prefer": "return=minimal"},
        )

    def get_notification_history(self, limit: int = 100) -> list[dict]:
        user_id = quote(self.user["id"], safe="")
        return self._request(
            "GET", "/rest/v1/notifications?user_id=eq." + user_id +
            "&select=id,title,message,notification_type,created_at,read_at,"
            "course_sections(subject,catalog_nbr,class_nbr,section_nbr)"
            "&order=created_at.desc&limit=" + str(max(1, min(250, int(limit)))),
            token=self._access_token(),
        )

    # ----- UC4 Availability History (stored per user in Supabase) -----
    def add_availability_history(self, section, before: str, after: str, changed_at: str) -> None:
        """Save one detected availability change to the user's Supabase history."""
        token = self._access_token()
        self._request(
            "POST", "/rest/v1/availability_history",
            token=token,
            payload={
                "user_id": self.user["id"],
                "course_section_id": self._resolve_catalog_section_id(section),
                "class_nbr": str(section.class_number),
                "previous_status": before,
                "new_status": after,
                "changed_at": changed_at,
            },
            extra_headers={"Prefer": "return=minimal"},
        )

    def get_availability_history(self, limit: int = 500) -> list[dict]:
        user_id = quote(self.user["id"], safe="")
        return self._request(
            "GET", "/rest/v1/availability_history?user_id=eq." + user_id +
            "&select=id,class_nbr,previous_status,new_status,changed_at"
            "&order=changed_at.desc&limit=" + str(max(1, min(1000, int(limit)))),
            token=self._access_token(),
        )

    def save_course(self, course_id: int) -> None:
        self._request(
            "POST", "/rest/v1/saved_courses?on_conflict=user_id,course_id",
            token=self._access_token(),
            payload={"user_id": self.user["id"], "course_id": course_id},
            extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )

    def sign_out(self) -> None:
        if self.session:
            try:
                self._request("POST", "/auth/v1/logout",
                              token=self.session.get("access_token"))
            except Exception:
                pass
        try:
            keyring.delete_password(SERVICE_NAME, REFRESH_TOKEN_ACCOUNT)
        except keyring.errors.PasswordDeleteError:
            pass
        self.session = None
        self.user = None
