from __future__ import annotations

import json
import tempfile
import unittest
from email.message import EmailMessage
from email.policy import default
from pathlib import Path
from zoneinfo import ZoneInfo

from bokiccio_poc.eml_body_export import export_eml, extract_body, find_eml_files


class EmlBodyExportTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.timezone = ZoneInfo("Asia/Tokyo")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_exports_base64_iso2022jp_using_received_at(self):
        message = EmailMessage()
        message["Date"] = "Fri, 7 Aug 2026 00:00:00 +0000"
        message.set_content("日本語の本文です。", charset="iso-2022-jp", cte="base64")
        eml_path = self.root / "message-1.eml"
        eml_path.write_bytes(message.as_bytes(policy=default))
        eml_path.with_suffix(".json").write_text(
            json.dumps({"received_at": "2026-08-08T01:23:45Z"}), encoding="utf-8"
        )

        output = export_eml(eml_path, self.root / ".tmp", self.timezone)

        self.assertEqual(self.root / ".tmp/2026080810/message-1.txt", output)
        self.assertEqual("日本語の本文です。\n", output.read_text(encoding="utf-8"))

    def test_prefers_plain_and_excludes_attachment(self):
        message = EmailMessage()
        message.set_content("plain本文", charset="utf-8", cte="quoted-printable")
        message.add_alternative("<html><body><p>HTML本文</p></body></html>", subtype="html")
        message.add_attachment("添付の文章", subtype="plain", filename="attachment.txt")

        body = extract_body(message)

        self.assertEqual("plain本文", body)
        self.assertNotIn("HTML本文", body)
        self.assertNotIn("添付の文章", body)

    def test_html_fallback_removes_markup_script_and_style(self):
        message = EmailMessage()
        message.set_content(
            "<html><style>p{color:red}</style><body><h1>件名</h1>"
            "<script>ignored()</script><p>本文 &amp; 続き</p></body></html>",
            subtype="html",
            charset="utf-8",
        )

        body = extract_body(message)

        self.assertEqual("件名\n\n本文 & 続き", body)

    def test_finds_eml_recursively_case_insensitive(self):
        nested = self.root / "2026/08/08/10"
        nested.mkdir(parents=True)
        first = nested / "one.eml"
        second = nested / "two.EML"
        ignored = nested / "three.txt"
        for path in (first, second, ignored):
            path.write_text("test", encoding="utf-8")

        self.assertEqual(
            sorted([first.resolve(), second.resolve()]),
            find_eml_files([self.root]),
        )


if __name__ == "__main__":
    unittest.main()
