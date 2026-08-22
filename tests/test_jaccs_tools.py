from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from bokiccio_poc.jaccs_common import (
    JACCS_ACCOUNT,
    JaccsFormatError,
    load_merchant_rules,
    match_entries,
    read_ledger_entries,
    read_statement,
    render_transactions,
)


class JaccsToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_csv(self, rows: str, encoding: str = "cp932") -> Path:
        path = self.root / "statement.csv"
        path.write_bytes(rows.replace("\n", "\r\n").encode(encoding))
        return path

    def test_reads_unconfirmed_csv_and_renders_transactions(self) -> None:
        csv_path = self.write_csv(
            "ダウンロード日,2026年8月2日\n"
            "ご利用年月日,ご利用店名/現地通貨額,ご利用者,支払開始年月,支払回数,ご利用金額（円）,手数料,費目\n"
            "2026/7/1,SAMPLE SUBSCRIPTION,本人,2026/8,1,330,0,未設定\n"
        )
        entries = read_statement(csv_path)
        self.assertEqual(1, len(entries))
        self.assertEqual(330, entries[0].amount)
        rendered = render_transactions(entries)
        self.assertIn("2026-07-01  'サンプル定期購入", rendered)
        self.assertIn("費用:定期購入  330 JPY", rendered)
        self.assertIn(JACCS_ACCOUNT, rendered)

    def test_reads_confirmed_csv_by_header_name(self) -> None:
        csv_path = self.write_csv(
            "2026年7月度のご利用代金明細\n"
            "ご利用年月日,ご利用店名/現地通貨額,ご利用者,支払開始年月,支払回数,今回何回目,ご利用金額（円）,手数料,今回のお支払金額（円）\n"
            "2026/6/17,SAMPLE SERVICE,本人,2026/7,1,1,3666,0,3666\n"
        )
        entries = read_statement(csv_path)
        self.assertEqual(3666, entries[0].amount)
        self.assertEqual("サンプルサービス", entries[0].profile.payee)

    def test_matches_aggregated_statement_rows_and_date_shift(self) -> None:
        csv_path = self.write_csv(
            "ご利用年月日,ご利用店名/現地通貨額,ご利用者,支払開始年月,支払回数,ご利用金額（円）\n"
            "2026/6/27,SAMPLE SUBSCRIPTION POINTS,本人,2026/7,1,180\n"
            "2026/6/27,SAMPLE SUBSCRIPTION POINTS,本人,2026/7,1,37\n"
            "2026/6/14,SAMPLE MARKET,本人,2026/7,1,5680\n"
        )
        ledger_path = self.root / "book.txn"
        ledger_path.write_text(
            "2026-06-27  'サンプル定期購入\n"
            "    費用:その他:ポイント  180 JPY\n"
            "    費用:その他:ポイント  37 JPY\n"
            f"    {JACCS_ACCOUNT}\n\n"
            "2026-06-03  'サンプル市場\n"
            "    費用:食費  4800 JPY\n"
            "    費用:その他:送料  880 JPY\n"
            f"    {JACCS_ACCOUNT}\n",
            encoding="utf-8",
        )
        result = match_entries(read_statement(csv_path), read_ledger_entries([ledger_path]))
        self.assertEqual(3, len(result.matched))
        self.assertEqual((), result.missing)

    def test_reports_only_unmatched_entries(self) -> None:
        csv_path = self.write_csv(
            "ご利用年月日,ご利用店名/現地通貨額,ご利用者,支払開始年月,支払回数,ご利用金額（円）\n"
            "2026/7/1,SAMPLE CLOUD,本人,2026/8,1,96\n"
            "2026/7/12,SAMPLE SUBSCRIPTION POINTS,本人,2026/8,1,33\n"
        )
        ledger_path = self.root / "book.txn"
        ledger_path.write_text(
            "2026-07-01  'サンプルクラウド\n"
            "    費用:通信費  87 JPY\n"
            "    費用:税金:消費税:税率10％  9 JPY\n"
            f"    {JACCS_ACCOUNT}\n",
            encoding="utf-8",
        )
        result = match_entries(read_statement(csv_path), read_ledger_entries([ledger_path]))
        self.assertEqual(1, len(result.matched))
        self.assertEqual([33], [entry.amount for entry in result.missing])

    def test_check_cli_returns_one_when_an_entry_is_missing(self) -> None:
        csv_path = self.write_csv(
            "ご利用年月日,ご利用店名/現地通貨額,ご利用者,支払開始年月,支払回数,ご利用金額（円）\n"
            "2026/7/12,SAMPLE SUBSCRIPTION POINTS,本人,2026/8,1,33\n"
        )
        ledger_path = self.root / "empty.txn"
        ledger_path.write_text("2026-07-12  '現金取引\n    費用:その他:使途不明金  33 JPY\n    資産:現金\n", encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, "-m", "bokiccio_poc.check_jaccs_txns", str(csv_path), "--ledger", str(ledger_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(1, completed.returncode)
        self.assertIn("missing=1", completed.stdout)

    def test_custom_rules_are_used_by_both_clis(self) -> None:
        csv_path = self.write_csv(
            "ご利用年月日,ご利用店名/現地通貨額,ご利用者,支払開始年月,支払回数,ご利用金額（円）\n"
            "2026/7/12,MY SHOP,本人,2026/8,1,123\n"
        )
        rules_path = self.root / "rules.json"
        rules_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "compatible_keys": [],
                    "rules": [
                        {
                            "patterns": ["MY SHOP", "Custom Payee"],
                            "amounts": [123],
                            "days": [12],
                            "key": "CUSTOM",
                            "payee": "Custom Payee",
                            "account": "費用:その他:テスト",
                            "comment": "custom rule",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ledger_path = self.root / "book.txn"
        ledger_path.write_text(
            "2026-07-12  'Custom Payee\n"
            "    費用:その他:テスト  123 JPY\n"
            f"    {JACCS_ACCOUNT}\n",
            encoding="utf-8",
        )
        converted = subprocess.run(
            [
                sys.executable,
                "-m",
                "bokiccio_poc.jaccs_csv_to_txn",
                str(csv_path),
                "--rules",
                str(rules_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, converted.returncode)
        self.assertIn("費用:その他:テスト  123 JPY     ; custom rule", converted.stdout)

        checked = subprocess.run(
            [
                sys.executable,
                "-m",
                "bokiccio_poc.check_jaccs_txns",
                str(csv_path),
                "--ledger",
                str(ledger_path),
                "--rules",
                str(rules_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, checked.returncode)
        self.assertIn("matched=1 missing=0", checked.stdout)

    def test_invalid_rules_json_is_rejected(self) -> None:
        rules_path = self.root / "invalid.json"
        rules_path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(JaccsFormatError, "JSONが不正"):
            load_merchant_rules(rules_path)

    def test_invalid_rules_structure_is_rejected(self) -> None:
        rules_path = self.root / "invalid-structure.json"
        rules_path.write_text('{"version": 1, "rules": [{}]}', encoding="utf-8")
        with self.assertRaisesRegex(JaccsFormatError, "patterns"):
            load_merchant_rules(rules_path)

    def test_non_utf8_rules_are_rejected(self) -> None:
        rules_path = self.root / "cp932-rules.json"
        rules_path.write_bytes('{"メモ": "設定"}'.encode("cp932"))
        with self.assertRaisesRegex(JaccsFormatError, "UTF-8"):
            load_merchant_rules(rules_path)


if __name__ == "__main__":
    unittest.main()
