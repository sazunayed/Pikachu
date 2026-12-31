from __future__ import annotations

import base64
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from livekit.agents.llm import ToolError, utils

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from google_tools import (
    GoogleConfig,
    GoogleWorkspaceTools,
    _extract_body,
    _parse_when,
)


def _config(tmp_path: Path) -> GoogleConfig:
    return GoogleConfig(
        credentials_file=tmp_path / "credentials.json",
        token_file=tmp_path / "token.json",
    )


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def test_get_tools_exposes_descriptions() -> None:
    tool_list = GoogleWorkspaceTools().get_tools()
    ids = {tool.id for tool in tool_list}
    assert ids == {"list_emails", "read_email", "list_calendar_events"}
    for tool in tool_list:
        schema = utils.build_legacy_openai_schema(tool)
        assert schema["function"]["description"]
        assert schema["function"]["parameters"]["type"] == "object"


async def test_not_connected_raises_tool_error(tmp_path: Path) -> None:
    tools = GoogleWorkspaceTools(config=_config(tmp_path))
    with pytest.raises(ToolError, match="not connected"):
        await tools.list_emails(None)
    with pytest.raises(ToolError, match="not connected"):
        await tools.read_email(None, message_id="m1")
    with pytest.raises(ToolError, match="not connected"):
        await tools.list_calendar_events(None)


async def test_list_emails_formats_messages(tmp_path: Path) -> None:
    gmail = MagicMock()
    messages = gmail.users.return_value.messages.return_value
    messages.list.return_value.execute.return_value = {
        "messages": [{"id": "m1"}, {"id": "m2"}],
        "resultSizeEstimate": 2,
    }
    messages.get.side_effect = [
        MagicMock(
            execute=MagicMock(
                return_value={
                    "id": "m1",
                    "threadId": "t1",
                    "snippet": "Hello &amp; welcome",
                    "labelIds": ["UNREAD", "INBOX"],
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "Alice <alice@example.com>"},
                            {"name": "To", "value": "me@example.com"},
                            {"name": "Subject", "value": "Lunch"},
                            {
                                "name": "Date",
                                "value": "Wed, 31 Dec 2026 10:00:00 +0000",
                            },
                        ]
                    },
                }
            )
        ),
        MagicMock(
            execute=MagicMock(
                return_value={
                    "id": "m2",
                    "threadId": "t2",
                    "snippet": "Second",
                    "labelIds": ["INBOX"],
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "Bob <bob@example.com>"},
                            {"name": "Subject", "value": "Invoice"},
                        ]
                    },
                }
            )
        ),
    ]
    tools = GoogleWorkspaceTools(config=_config(tmp_path), gmail_service=gmail)
    result = await tools.list_emails(
        None, query="from:alice", max_results=5, unread_only=True
    )
    messages.list.assert_called_once_with(
        userId="me", maxResults=5, q="from:alice is:unread"
    )
    assert result["query"] == "from:alice is:unread"
    assert result["count"] == 2
    assert result["result_size_estimate"] == 2
    first = result["emails"][0]
    assert first["id"] == "m1"
    assert first["from"] == "Alice <alice@example.com>"
    assert first["subject"] == "Lunch"
    assert first["snippet"] == "Hello & welcome"
    assert first["unread"] is True
    second = result["emails"][1]
    assert second["subject"] == "Invoice"
    assert second["to"] == ""
    assert second["unread"] is False

    empty_gmail = MagicMock()
    empty_gmail.users.return_value.messages.return_value.list.return_value.execute.return_value = {
        "messages": []
    }
    empty_tools = GoogleWorkspaceTools(
        config=_config(tmp_path), gmail_service=empty_gmail
    )
    empty = await empty_tools.list_emails(None)
    assert empty["count"] == 0
    assert empty["emails"] == []
    empty_gmail.users.return_value.messages.return_value.list.assert_called_once_with(
        userId="me", maxResults=5
    )


async def test_read_email_extracts_plain_and_html_bodies(tmp_path: Path) -> None:
    gmail = MagicMock()
    get_mock = gmail.users.return_value.messages.return_value.get
    plain_body = "Hello from plain text"
    get_mock.return_value.execute.return_value = {
        "id": "m1",
        "threadId": "t1",
        "snippet": "Hello",
        "labelIds": ["UNREAD"],
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": "Alice <alice@example.com>"},
                {"name": "Cc", "value": "carol@example.com"},
                {"name": "Subject", "value": "Details"},
                {"name": "Date", "value": "Wed, 31 Dec 2026 10:00:00 +0000"},
            ],
            "parts": [
                {
                    "mimeType": "text/plain",
                    "body": {"data": _b64(plain_body)},
                },
                {
                    "mimeType": "text/html",
                    "body": {"data": _b64("<p>HTML version</p>")},
                },
            ],
        },
    }
    tools = GoogleWorkspaceTools(config=_config(tmp_path), gmail_service=gmail)
    result = await tools.read_email(None, message_id="m1")
    assert result["id"] == "m1"
    assert result["from"] == "Alice <alice@example.com>"
    assert result["cc"] == "carol@example.com"
    assert result["subject"] == "Details"
    assert result["body"] == plain_body
    assert result["body_truncated"] is False
    assert result["unread"] is True
    get_mock.assert_called_once_with(userId="me", id="m1", format="full")

    with pytest.raises(ToolError, match="message id"):
        await tools.read_email(None, message_id="   ")

    html_payload = {
        "mimeType": "text/html",
        "body": {
            "data": _b64(
                "<html><style>p{color:red}</style><body><p>Hello <b>world</b></p>"
                "<script>alert('x')</script></body></html>"
            )
        },
    }
    assert _extract_body(html_payload) == "Hello world"

    long_payload = {
        "mimeType": "text/plain",
        "body": {"data": _b64("a" * 9000)},
    }
    gmail2 = MagicMock()
    gmail2.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "id": "m2",
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "Subject", "value": "Long"}],
            "body": {"data": _b64("a" * 9000)},
        },
    }
    tools2 = GoogleWorkspaceTools(config=_config(tmp_path), gmail_service=gmail2)
    long_result = await tools2.read_email(None, message_id="m2")
    assert len(long_result["body"]) == 8000
    assert long_result["body_truncated"] is True
    assert _extract_body(long_payload) == "a" * 9000


async def test_list_calendar_events_and_filters(tmp_path: Path) -> None:
    calendar = MagicMock()
    list_mock = calendar.events.return_value.list
    list_mock.return_value.execute.return_value = {
        "items": [
            {
                "id": "e1",
                "summary": "Standup",
                "start": {"dateTime": "2026-12-31T10:00:00+00:00"},
                "end": {"dateTime": "2026-12-31T10:30:00+00:00"},
                "location": "Room 1",
                "description": "Daily sync",
                "status": "confirmed",
            },
            {
                "id": "e2",
                "start": {"date": "2026-12-31"},
                "end": {"date": "2027-01-01"},
            },
        ]
    }
    tools = GoogleWorkspaceTools(config=_config(tmp_path), calendar_service=calendar)
    result = await tools.list_calendar_events(
        None,
        time_min="2026-12-31",
        time_max="2026-12-31",
        query="sync",
        max_results=50,
    )
    kwargs = list_mock.call_args.kwargs
    assert kwargs["calendarId"] == "primary"
    assert kwargs["singleEvents"] is True
    assert kwargs["orderBy"] == "startTime"
    assert kwargs["maxResults"] == 20
    assert kwargs["q"] == "sync"
    assert kwargs["timeMin"].startswith("2026-12-31T00:00:00")
    assert kwargs["timeMax"].startswith("2026-12-31T23:59:59")
    assert result["count"] == 2
    first = result["events"][0]
    assert first["summary"] == "Standup"
    assert first["start"] == "2026-12-31T10:00:00+00:00"
    assert first["location"] == "Room 1"
    assert first["all_day"] is False
    second = result["events"][1]
    assert second["summary"] == "(no title)"
    assert second["start"] == "2026-12-31"
    assert second["all_day"] is True


async def test_list_calendar_events_defaults_and_validation(tmp_path: Path) -> None:
    calendar = MagicMock()
    list_mock = calendar.events.return_value.list
    list_mock.return_value.execute.return_value = {"items": []}
    tools = GoogleWorkspaceTools(config=_config(tmp_path), calendar_service=calendar)
    now = datetime.now().astimezone()
    today = now.date().isoformat()
    result = await tools.list_calendar_events(None, time_min="today", time_max="today")
    assert result["count"] == 0
    assert result["time_min"].startswith(f"{today}T00:00:00")
    assert result["time_max"].startswith(f"{today}T23:59:59")

    await tools.list_calendar_events(None)
    default_kwargs = list_mock.call_args.kwargs
    assert default_kwargs["maxResults"] == 10
    assert "q" not in default_kwargs
    assert default_kwargs["timeMin"] < default_kwargs["timeMax"]

    with pytest.raises(ToolError, match="Invalid time"):
        await tools.list_calendar_events(None, time_min="someday")
    with pytest.raises(ToolError, match="after time_min"):
        await tools.list_calendar_events(
            None, time_min="2026-12-31", time_max="2026-12-30"
        )


def test_parse_when_relative_keywords() -> None:
    now = datetime(2026, 12, 31, 15, 30, 0).astimezone()
    assert _parse_when("today", is_end=False, now=now).date() == now.date()
    tomorrow = _parse_when("tomorrow", is_end=False, now=now)
    assert (tomorrow.date() - now.date()).days == 1
    assert _parse_when("day_after_tomorrow", is_end=False, now=now).hour == 0
    end_today = _parse_when("today", is_end=True, now=now)
    assert end_today.hour == 23 and end_today.minute == 59
    assert _parse_when("now", is_end=False, now=now) == now
    with pytest.raises(ToolError):
        _parse_when("not-a-date", is_end=False, now=now)
    assert _parse_when("2026-12-31T10:00:00Z", is_end=False, now=now).tzinfo
