from __future__ import annotations

import base64
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bokiccio_poc.gmail_hourly_export import (
    GmailExportError,
    HourWindow,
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
        return self.response


class FakeLabels:
    def __init__(self, labels):
        self.labels = labels

    def list(self, **_kwargs):
        return FakeRequest({"labels": self.labels})


class FakeMessages:
    def __init__(self, pages, messages):
        self.pages = pages
        self.messages = messages
        self.raw_calls = 0

    def list(self, **kwargs):
        token = kwargs.get("pageToken")
        return FakeRequest(self.pages[token])

    def get(self, **kwargs):
        message = self.messages[kwargs["id"]]
        if kwargs["format"] == "raw":
            self.raw_calls += 1
            return FakeRequest(message["raw"])
        return FakeRequest(message["metadata"])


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
                    "labelIds": ["Label_1"],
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
        self.assertEqual(raw_email, (self.root / "output/2026/08/08/10/inside.eml").read_bytes())
        metadata = json.loads((self.root / "output/2026/08/08/10/inside.json").read_text())
        self.assertEqual("test", metadata["headers"]["Subject"])
        self.assertTrue((self.root / "output/2026/08/08/10/manifest.json").exists())

        second = export_window(**arguments)
        self.assertEqual(("inside",), second.existing_ids)
        self.assertEqual(1, fake_messages.raw_calls)


if __name__ == "__main__":
    unittest.main()
