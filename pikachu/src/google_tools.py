from __future__ import annotations

import asyncio
import base64
import html
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from livekit.agents import RunContext, function_tool
from livekit.agents.llm import ToolError

GOOGLE_SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
)

_DEFAULT_CREDENTIALS_FILE = "~/.config/pikachu/google_credentials.json"
_DEFAULT_TOKEN_FILE = "~/.config/pikachu/google_token.json"
_MAX_EMAIL_BODY_CHARS = 8000


@dataclass(frozen=True)
class GoogleConfig:
    credentials_file: Path
    token_file: Path

    @classmethod
    def from_env(cls) -> GoogleConfig:
        credentials = Path(
            os.getenv("PIKACHU_GOOGLE_CREDENTIALS_FILE", _DEFAULT_CREDENTIALS_FILE)
        ).expanduser()
        token = Path(
            os.getenv("PIKACHU_GOOGLE_TOKEN_FILE", _DEFAULT_TOKEN_FILE)
        ).expanduser()
        return cls(credentials_file=credentials, token_file=token)


def _load_credentials(config: GoogleConfig) -> Credentials:
    token_file = config.token_file
    credentials: Credentials | None = None
    if token_file.is_file():
        try:
            credentials = Credentials.from_authorized_user_file(
                str(token_file), list(GOOGLE_SCOPES)
            )
        except (OSError, ValueError):
            credentials = None
    if credentials is not None and credentials.valid:
        return credentials
    if credentials is not None and credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(Request())
        except (GoogleAuthError, OSError) as exc:
            raise ToolError(
                "Google authorization could not be refreshed. Run "
                "`uv run python scripts/google_auth.py` again on this computer."
            ) from exc
        try:
            token_file.parent.mkdir(parents=True, exist_ok=True)
            token_file.write_text(credentials.to_json(), encoding="utf-8")
            token_file.chmod(0o600)
        except OSError:
            pass
        return credentials
    raise ToolError(
        "Google account is not connected. Run `uv run python scripts/google_auth.py` "
        "once on this computer to authorize read-only Gmail and Calendar access, "
        "then try again."
    )


def _message_headers(message: dict[str, Any]) -> dict[str, str]:
    payload = message.get("payload") or {}
    headers: dict[str, str] = {}
    for item in payload.get("headers") or []:
        name = str(item.get("name", "")).casefold()
        if name and name not in headers:
            headers[name] = str(item.get("value", ""))
    return headers


def _extract_body(payload: dict[str, Any]) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        mime_type = str(part.get("mimeType", "")).casefold()
        data = (part.get("body") or {}).get("data")
        if data:
            try:
                padding = "=" * (-len(data) % 4)
                decoded = base64.urlsafe_b64decode(data + padding).decode(
                    "utf-8", errors="replace"
                )
            except (TypeError, ValueError):
                decoded = ""
            if decoded:
                if mime_type == "text/plain":
                    plain_parts.append(decoded)
                elif mime_type == "text/html":
                    html_parts.append(decoded)
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        text = "\n".join(html_parts)
        text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()
    return ""


def _parse_when(value: str | None, *, is_end: bool, now: datetime) -> datetime:
    if value is None or not value.strip():
        return now
    text = value.strip().casefold()
    local_now = now.astimezone()
    local_tz = local_now.tzinfo
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    if text == "now":
        return local_now
    day_offsets = {
        "yesterday": -1,
        "today": 0,
        "tomorrow": 1,
        "day_after_tomorrow": 2,
        "day after tomorrow": 2,
    }
    if text in day_offsets:
        day_start = midnight + timedelta(days=day_offsets[text])
        if is_end:
            return day_start + timedelta(days=1) - timedelta(seconds=1)
        return day_start
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            parsed = datetime.fromisoformat(raw).replace(tzinfo=local_tz)
            if is_end:
                parsed = parsed + timedelta(days=1) - timedelta(seconds=1)
        else:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=local_tz)
    except ValueError as exc:
        raise ToolError(
            f"Invalid time '{value}'. Use ISO 8601 like 2026-12-31 or "
            "2026-12-31T15:00:00, or one of: now, today, tomorrow, "
            "day_after_tomorrow, yesterday."
        ) from exc
    return parsed


def _to_rfc3339(value: datetime) -> str:
    return value.astimezone().isoformat(timespec="seconds").replace("+00:00", "Z")


class GoogleWorkspaceTools:
    """Read-only Gmail and Google Calendar tools exposed to the voice agent."""

    def __init__(
        self,
        config: GoogleConfig | None = None,
        *,
        gmail_service: Any | None = None,
        calendar_service: Any | None = None,
        credentials: Any | None = None,
    ) -> None:
        self.config = config or GoogleConfig.from_env()
        self._credentials = credentials
        self._gmail_service = gmail_service
        self._calendar_service = calendar_service

    def get_tools(self) -> list[Any]:
        from livekit.agents.llm.tool_context import find_function_tools

        return list(find_function_tools(self))

    def _get_credentials(self) -> Credentials:
        if self._credentials is None:
            self._credentials = _load_credentials(self.config)
        return self._credentials

    def _gmail(self) -> Any:
        if self._gmail_service is None:
            try:
                self._gmail_service = build(
                    "gmail",
                    "v1",
                    credentials=self._get_credentials(),
                    cache_discovery=False,
                )
            except ToolError:
                raise
            except Exception as exc:
                raise ToolError(f"Could not start the Gmail client: {exc}") from exc
        return self._gmail_service

    def _calendar(self) -> Any:
        if self._calendar_service is None:
            try:
                self._calendar_service = build(
                    "calendar",
                    "v3",
                    credentials=self._get_credentials(),
                    cache_discovery=False,
                )
            except ToolError:
                raise
            except Exception as exc:
                raise ToolError(f"Could not start the Calendar client: {exc}") from exc
        return self._calendar_service

    @staticmethod
    def _execute(request: Any, action: str) -> dict[str, Any]:
        try:
            result = request.execute()
        except HttpError as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            raise ToolError(
                f"{action} failed with HTTP {status or 'error'}. Check that the Gmail "
                "and Google Calendar APIs are enabled for your Google Cloud project."
            ) from exc
        except Exception as exc:
            raise ToolError(f"{action} failed: {exc}") from exc
        return result if isinstance(result, dict) else {}

    @function_tool()
    async def list_emails(
        self,
        context: RunContext,
        query: str | None = None,
        max_results: int = 5,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        """List recent emails from the user's Gmail, read-only. Optionally pass a Gmail search query such as from:alice, subject:invoice, or newer_than:7d; set unread_only=true for unread mail only. Returns message ids, senders, subjects, dates and snippets. Use read_email with an id to read the full message. Never modifies Gmail."""
        return await asyncio.to_thread(
            self._list_emails_sync, query, max_results, unread_only
        )

    def _list_emails_sync(
        self, query: str | None, max_results: int, unread_only: bool
    ) -> dict[str, Any]:
        try:
            limit = max(1, min(int(max_results or 5), 10))
        except (TypeError, ValueError):
            limit = 5
        query_parts: list[str] = []
        if query and query.strip():
            query_parts.append(query.strip())
        if unread_only:
            query_parts.append("is:unread")
        gmail_query = " ".join(query_parts)
        params: dict[str, Any] = {"userId": "me", "maxResults": limit}
        if gmail_query:
            params["q"] = gmail_query
        gmail = self._gmail()
        listing = self._execute(gmail.users().messages().list(**params), "Gmail search")
        emails: list[dict[str, Any]] = []
        for item in (listing.get("messages") or [])[:limit]:
            message_id = item.get("id")
            if not message_id:
                continue
            message = self._execute(
                gmail.users()
                .messages()
                .get(
                    userId="me",
                    id=message_id,
                    format="metadata",
                    metadataHeaders=["From", "To", "Subject", "Date"],
                ),
                "Gmail read",
            )
            headers = _message_headers(message)
            emails.append(
                {
                    "id": message.get("id", message_id),
                    "thread_id": message.get("threadId"),
                    "from": headers.get("from", ""),
                    "to": headers.get("to", ""),
                    "subject": headers.get("subject", "(no subject)"),
                    "date": headers.get("date", ""),
                    "snippet": html.unescape(message.get("snippet", "") or ""),
                    "unread": "UNREAD" in (message.get("labelIds") or []),
                }
            )
        return {
            "query": gmail_query,
            "count": len(emails),
            "emails": emails,
            "result_size_estimate": listing.get("resultSizeEstimate"),
        }

    @function_tool()
    async def read_email(
        self,
        context: RunContext,
        message_id: str,
    ) -> dict[str, Any]:
        """Read one email from the user's Gmail by its message id (get the id from list_emails first). Read-only; returns headers and a plain-text body capped at about 8000 characters. Never sends, replies, archives, or deletes email."""
        message_key = (message_id or "").strip()
        if not message_key:
            raise ToolError(
                "A message id is required. Call list_emails first to find one."
            )
        return await asyncio.to_thread(self._read_email_sync, message_key)

    def _read_email_sync(self, message_id: str) -> dict[str, Any]:
        gmail = self._gmail()
        message = self._execute(
            gmail.users().messages().get(userId="me", id=message_id, format="full"),
            "Gmail read",
        )
        headers = _message_headers(message)
        full_body = _extract_body(message.get("payload") or {})
        body_truncated = len(full_body) > _MAX_EMAIL_BODY_CHARS
        return {
            "id": message.get("id", message_id),
            "thread_id": message.get("threadId"),
            "from": headers.get("from", ""),
            "to": headers.get("to", ""),
            "cc": headers.get("cc", ""),
            "subject": headers.get("subject", "(no subject)"),
            "date": headers.get("date", ""),
            "snippet": html.unescape(message.get("snippet", "") or ""),
            "unread": "UNREAD" in (message.get("labelIds") or []),
            "body": full_body[:_MAX_EMAIL_BODY_CHARS],
            "body_truncated": body_truncated,
        }

    @function_tool()
    async def list_calendar_events(
        self,
        context: RunContext,
        time_min: str | None = None,
        time_max: str | None = None,
        query: str | None = None,
        max_results: int = 10,
    ) -> dict[str, Any]:
        """List events from the user's primary Google Calendar, read-only. time_min and time_max accept ISO 8601 dates or times (for example 2026-12-31) or relative keywords: now, today, tomorrow, day_after_tomorrow, yesterday. For a single day pass the same relative keyword for both time_min and time_max (for example both today). Leave both empty for the next 7 days. query filters by text; max_results is capped at 20. Never creates, edits, or deletes events."""
        return await asyncio.to_thread(
            self._list_calendar_events_sync,
            time_min,
            time_max,
            query,
            max_results,
        )

    def _list_calendar_events_sync(
        self,
        time_min: str | None,
        time_max: str | None,
        query: str | None,
        max_results: int,
    ) -> dict[str, Any]:
        now = datetime.now().astimezone()
        start = _parse_when(time_min, is_end=False, now=now) if time_min else now
        if time_max:
            end = _parse_when(time_max, is_end=True, now=now)
        else:
            end = start + timedelta(days=7)
        if end <= start:
            raise ToolError("time_max must be after time_min.")
        try:
            limit = max(1, min(int(max_results or 10), 20))
        except (TypeError, ValueError):
            limit = 10
        params: dict[str, Any] = {
            "calendarId": "primary",
            "timeMin": _to_rfc3339(start),
            "timeMax": _to_rfc3339(end),
            "singleEvents": True,
            "orderBy": "startTime",
            "maxResults": limit,
        }
        if query and query.strip():
            params["q"] = query.strip()
        calendar = self._calendar()
        result = self._execute(calendar.events().list(**params), "Calendar read")
        events: list[dict[str, Any]] = []
        for item in result.get("items") or []:
            start_info = item.get("start") or {}
            end_info = item.get("end") or {}
            events.append(
                {
                    "id": item.get("id"),
                    "summary": item.get("summary") or "(no title)",
                    "start": start_info.get("dateTime") or start_info.get("date"),
                    "end": end_info.get("dateTime") or end_info.get("date"),
                    "all_day": "date" in start_info and "dateTime" not in start_info,
                    "location": item.get("location", ""),
                    "description": (item.get("description") or "")[:300],
                    "status": item.get("status", ""),
                }
            )
        return {
            "time_min": _to_rfc3339(start),
            "time_max": _to_rfc3339(end),
            "timezone": str(start.tzinfo),
            "count": len(events),
            "events": events,
        }
