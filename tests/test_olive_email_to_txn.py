from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from bokiccio_poc.olive_email_to_txn import (
    OliveAccounts,
    OliveTxnError,
    find_text_files,
    load_accounts,
    output_path,
    parse_olive_debit_text,
    read_payments,
    render_transactions,
    write_new_file,
)


def debit_mail(*, used_at: str, merchant: str, amount: str, approval: str) -> str:
    return (
        "いつもＯｌｉｖｅフレキシブルペイをご利用頂きありがとうございます。\n"
        "お客様のカードご利用内容（デビットモード）をお知らせいたします。\n\n"
        f"◇利用日  ：{used_at}\n"
        f"◇利用先　：{merchant}\n"
        f"◇利用金額：{amount}円\n"
        f"◇承認番号：{approval}\n"
    )


class OliveEmailToTxnTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_parses_fullwidth_debit_notification_and_renders_txn(self):
        source = self.root / "message.txt"
        payments = parse_olive_debit_text(
            debit_mail(
                used_at="2026/08/08 08:57:20",
                merchant="PAYPAL *STEAM GAMES",
                amount="1,408",
                approval="668143",
            ),
            source,
        )
        self.assertEqual(1, len(payments))
        self.assertEqual(1408, payments[0].amount)
        self.assertEqual(datetime(2026, 8, 8, 8, 57, 20), payments[0].used_at)

        rendered = render_transactions(
            payments,
            OliveAccounts("費用:未設定", "資産:決済口座"),
        )
        self.assertEqual(
            "2026-08-08  'PAYPAL *STEAM GAMES\n"
            "    費用:未設定  1408 JPY\n"
            "    資産:決済口座\n",
            rendered,
        )

    def test_ignores_credit_mode_and_unrelated_mail(self):
        credit = (
            "カード会社からのお知らせです。\n"
            "ご利用カード：Ｏｌｉｖｅ ゴールド／クレジット\n"
            "◇利用日：2026/08/05\n◇利用先：SHOP\n◇利用金額：724円\n"
        )
        self.assertEqual([], parse_olive_debit_text(credit, self.root / "credit.txt"))
        self.assertEqual([], parse_olive_debit_text("振込入金のお知らせ", self.root / "bank.txt"))

    def test_custom_config_is_loaded(self):
        config = self.root / "accounts.json"
        config.write_text(
            json.dumps(
                {
                    "version": 1,
                    "debit_account": "費用:テスト",
                    "credit_account": "資産:テスト",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.assertEqual(OliveAccounts("費用:テスト", "資産:テスト"), load_accounts(config))

    def test_default_config_has_requested_accounts(self):
        self.assertEqual(
            OliveAccounts("費用:未設定", "資産:決済口座"),
            load_accounts(),
        )

    def test_recurses_sorts_and_deduplicates_notifications(self):
        earlier = debit_mail(
            used_at="2026/08/08 00:09:40", merchant="STORE A", amount="50", approval="395503"
        )
        later = debit_mail(
            used_at="2026/08/08 10:12:20", merchant="STORE B", amount="640", approval="750347"
        )
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "later.txt").write_text(later, encoding="utf-8")
        (nested / "earlier.txt").write_text(earlier, encoding="utf-8")
        (nested / "duplicate.txt").write_text(earlier, encoding="utf-8")
        (nested / "ignored.txt").write_text("別のメール", encoding="utf-8")

        payments, ignored = read_payments(find_text_files([self.root]))

        self.assertEqual(["STORE A", "STORE B"], [payment.merchant for payment in payments])
        self.assertEqual(1, ignored)

    def test_rejects_incomplete_debit_notification(self):
        text = (
            "Oliveフレキシブルペイ デビットモード\n"
            "◇利用日：2026/08/08 10:12:20\n◇利用金額：640円\n"
        )
        with self.assertRaisesRegex(OliveTxnError, "項目が不足"):
            parse_olive_debit_text(text, self.root / "broken.txt")

    def test_output_name_and_existing_file_protection(self):
        path = output_path(self.root, datetime(2026, 8, 8, 12, 34, 56))
        self.assertEqual(self.root / "Olive-20260808-123456.txn", path)
        write_new_file(path, "transaction\n")
        self.assertEqual("transaction\n", path.read_text(encoding="utf-8"))
        with self.assertRaisesRegex(OliveTxnError, "既に存在"):
            write_new_file(path, "replacement\n")
        self.assertEqual("transaction\n", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
