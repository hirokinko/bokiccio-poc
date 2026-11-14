from __future__ import annotations

import base64
import json
import tempfile
import unittest
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from bokiccio_poc.gmail_hourly_export import (
    GmailExportError,
    HourWindow,
    _run,
    _validate_token_scopes,
    exclusive_lock,
    export_window,
    iter_hour_windows,
    load_state,
    parse_hour,
    resolve_label,
    save_state,
)


class FakeRequest:
    def __init__(self, response):
        self.response = response

    def execute(self):
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


class FakeLabels:
    def __init__(self, labels):
        self.labels = labels

    def list(self, **_kwargs):
        return FakeRequest({"labels": self.labels})


class FakeMessages:
    def __init__(self, pages, messages, modify_error=None):
        self.pages = pages
        self.messages = messages
        self.modify_error = modify_error
        self.raw_calls = 0
        self.modify_calls = []

    def list(self, **kwargs):
        token = kwargs.get("pageToken")
        return FakeRequest(self.pages[token])

    def get(self, **kwargs):
        message = self.messages[kwargs["id"]]
        if kwargs["format"] == "raw":
            self.raw_calls += 1
            return FakeRequest(message["raw"])
        return FakeRequest(message["metadata"])

    def modify(self, **kwargs):
        self.modify_calls.append(kwargs)
        if self.modify_error:
            return FakeRequest(self.modify_error)
        return FakeRequest({"id": kwargs["id"]})


class FakeUsers:
    def __init__(self, labels, messages):
        self._labels = labels
        self._messages = messages

    def labels(self):
        return self._labels

    def messages(self):
        return self._messages


class FakeService:
    def __init__(self, labels, messages):
        self._users = FakeUsers(labels, messages)

    def users(self):
        return self._users


class GmailHourlyExportTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.timezone = ZoneInfo("Asia/Tokyo")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_hour_windows_and_state_resume(self):
        start = parse_hour("2026-08-08T10:00:00+09:00", self.timezone)
        end = parse_hour("2026-08-08T13:00:00+09:00", self.timezone)
        windows = list(iter_hour_windows(start, end, self.timezone))
        self.assertEqual(3, len(windows))
        self.assertEqual(11, windows[0].end.hour)
        with self.assertRaisesRegex(GmailExportError, "正時"):
            parse_hour("2026-08-08T10:30:00+09:00", self.timezone)

        state_path = self.root / "state.json"
        save_state(
            state_path,
            label_id="Label_1",
            label_name="対象ラベル",
            query="has:attachment",
            timezone_name="Asia/Tokyo",
            next_start=windows[0].end,
        )
        resumed = load_state(
            state_path,
            label_id="Label_1",
            query="has:attachment",
            timezone_name="Asia/Tokyo",
        )
        self.assertEqual(windows[0].end.astimezone(UTC), resumed)

    def test_resolve_label_uses_exact_name_or_id(self):
        service = FakeService(
            FakeLabels([{"id": "Label_1", "name": "対象ラベル"}]),
            FakeMessages({}, {}),
        )
        self.assertEqual("Label_1", resolve_label(service, "対象ラベル")["id"])
        self.assertEqual("対象ラベル", resolve_label(service, "Label_1")["name"])
        with self.assertRaisesRegex(GmailExportError, "見つかりません"):
            resolve_label(service, "対象")

    def test_exclusive_lock_rejects_overlapping_run(self):
        lock_path = self.root / "state.lock"
        with exclusive_lock(lock_path):
            with self.assertRaisesRegex(GmailExportError, "既に実行中"):
                with exclusive_lock(lock_path):
                    self.fail("重複ロックを取得してはいけません")

    def test_export_paginates_filters_and_is_idempotent(self):
        window = HourWindow(
            datetime(2026, 8, 8, 10, tzinfo=self.timezone),
            datetime(2026, 8, 8, 11, tzinfo=self.timezone),
        )
        inside_ms = int(datetime(2026, 8, 8, 10, 15, tzinfo=self.timezone).timestamp() * 1000)
        boundary_ms = int(window.end.timestamp() * 1000)
        raw_email = b"From: sender@example.com\r\nSubject: test\r\n\r\nbody\r\n"
        encoded = base64.urlsafe_b64encode(raw_email).decode("ascii").rstrip("=")
        pages = {
            None: {"messages": [{"id": "inside"}], "nextPageToken": "next"},
            "next": {"messages": [{"id": "boundary"}]},
        }
        messages = {
            "inside": {
                "metadata": {
                    "id": "inside",
                    "threadId": "thread-1",
                    "internalDate": str(inside_ms),
                    "labelIds": ["Label_1", "INBOX", "UNREAD"],
                    "payload": {"headers": [{"name": "Subject", "value": "test"}]},
                },
                "raw": {"raw": encoded, "sizeEstimate": len(raw_email)},
            },
            "boundary": {
                "metadata": {
                    "id": "boundary",
                    "threadId": "thread-2",
                    "internalDate": str(boundary_ms),
                    "labelIds": ["Label_1"],
                    "payload": {"headers": []},
                },
                "raw": {"raw": encoded},
            },
        }
        fake_messages = FakeMessages(pages, messages)
        service = FakeService(
            FakeLabels([{"id": "Label_1", "name": "対象ラベル"}]),
            fake_messages,
        )
        arguments = {
            "service": service,
            "user_id": "me",
            "label": {"id": "Label_1", "name": "対象ラベル"},
            "extra_query": "has:attachment",
            "output_root": self.root / "output",
            "window": window,
        }
        first = export_window(**arguments)
        self.assertEqual(("inside",), first.exported_ids)
        self.assertEqual(("inside",), first.archived_ids)
        self.assertEqual(raw_email, (self.root / "output/2026/08/08/10/inside.eml").read_bytes())
        metadata = json.loads((self.root / "output/2026/08/08/10/inside.json").read_text())
        self.assertEqual("test", metadata["headers"]["Subject"])
        manifest = json.loads((self.root / "output/2026/08/08/10/manifest.json").read_text())
        self.assertEqual(["inside"], manifest["archived_ids"])

        second = export_window(**arguments)
        self.assertEqual(("inside",), second.existing_ids)
        self.assertEqual(("inside",), second.archived_ids)
        self.assertEqual(1, fake_messages.raw_calls)
        self.assertEqual(
            [
                {
                    "userId": "me",
                    "id": "inside",
                    "body": {"removeLabelIds": ["INBOX", "UNREAD"]},
                },
                {
                    "userId": "me",
                    "id": "inside",
                    "body": {"removeLabelIds": ["INBOX", "UNREAD"]},
                },
            ],
            fake_messages.modify_calls,
        )

    def test_export_does_not_archive_before_local_save_succeeds(self):
        window = HourWindow(
            datetime(2026, 8, 8, 10, tzinfo=self.timezone),
            datetime(2026, 8, 8, 11, tzinfo=self.timezone),
        )
        inside_ms = int(datetime(2026, 8, 8, 10, 15, tzinfo=self.timezone).timestamp() * 1000)
        encoded = base64.urlsafe_b64encode(b"body").decode("ascii").rstrip("=")
        fake_messages = FakeMessages(
            {None: {"messages": [{"id": "inside"}]}},
            {
                "inside": {
                    "metadata": {
                        "id": "inside",
                        "internalDate": str(inside_ms),
                        "labelIds": ["Label_1", "INBOX", "UNREAD"],
                        "payload": {"headers": []},
                    },
                    "raw": {"raw": encoded},
                }
            },
        )
        service = FakeService(FakeLabels([]), fake_messages)

        with patch("bokiccio_poc.gmail_hourly_export._atomic_write", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                export_window(
                    service,
                    user_id="me",
                    label={"id": "Label_1", "name": "対象ラベル"},
                    extra_query="",
                    output_root=self.root / "output",
                    window=window,
                )

        self.assertEqual([], fake_messages.modify_calls)

    def test_archive_failure_does_not_advance_state(self):
        inside_ms = int(datetime(2026, 8, 8, 10, 15, tzinfo=self.timezone).timestamp() * 1000)
        encoded = base64.urlsafe_b64encode(b"body").decode("ascii").rstrip("=")
        fake_messages = FakeMessages(
            {None: {"messages": [{"id": "inside"}]}},
            {
                "inside": {
                    "metadata": {
                        "id": "inside",
                        "internalDate": str(inside_ms),
                        "labelIds": ["Label_1", "INBOX", "UNREAD"],
                        "payload": {"headers": []},
                    },
                    "raw": {"raw": encoded},
                }
            },
            modify_error=RuntimeError("archive failed"),
        )
        service = FakeService(
            FakeLabels([{"id": "Label_1", "name": "対象ラベル"}]),
            fake_messages,
        )
        state_path = self.root / "state.json"
        args = Namespace(
            timezone="Asia/Tokyo",
            until="2026-08-08T11:00:00+09:00",
            credentials=self.root / "credentials.json",
            token=self.root / "token.json",
            label="対象ラベル",
            user_id="me",
            query="",
            since="2026-08-08T10:00:00+09:00",
            output=self.root / "output",
        )

        with patch("bokiccio_poc.gmail_hourly_export.build_gmail_service", return_value=service):
            with self.assertRaisesRegex(RuntimeError, "archive failed"):
                _run(args, state_path)

        self.assertFalse(state_path.exists())

    def test_validate_token_scopes_rejects_readonly_token(self):
        token_path = self.root / "token.json"
        credentials = Mock()
        credentials.has_scopes.return_value = False

        with self.assertRaisesRegex(
            GmailExportError,
            r"gmail\.modify権限.*トークンを削除して再認証.*token\.json",
        ):
            _validate_token_scopes(credentials, token_path)

        credentials.has_scopes.assert_called_once_with(
            ["https://www.googleapis.com/auth/gmail.modify"]
        )


if __name__ == "__main__":
    unittest.main()
