from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import EmailMessage
from pathlib import Path

from bokiccio_poc import amazonpay_email_to_txn as amazonpay


BODY = """サンプル販売店 にて￥1,000 のお支払いが完了しました。

お取引の概要

ご請求金額           ￥1,000
お支払い方法          Visa **0000
処理日               2026年1月2日金曜日 2:43:53 JST
Amazon Pay注文番号   P01-1234567-7654321

Amazon Pay サポート
"""


def write_eml(path: Path, body: str, *, html: bool = False) -> None:
    message = EmailMessage()
    message["From"] = amazonpay.SENDER
    message["Subject"] = "サンプル販売店: Amazon Pay ご請求内容のお知らせ"
    message["Message-ID"] = f"<{path.stem}@example.invalid>"
    if html:
        lines = body.splitlines()
        for index, line in enumerate(lines):
            label, spaces, value = line.partition("   ")
            if spaces:
                lines[index] = f"{label}\n{value.strip()}"
        body = "".join(f"<div>{line}</div>" for line in "\n".join(lines).splitlines())
    message.set_content(body, subtype="html" if html else "plain")
    path.write_bytes(message.as_bytes())


class AmazonPayEmailToTxnTest(unittest.TestCase):
    def test_merges_plain_and_html_copies_and_keeps_separate_orders(self) -> None:
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()) as stdout:
            root = Path(temp)
            write_eml(root / "plain.eml", BODY)
            write_eml(root / "html.eml", BODY, html=True)
            write_eml(root / "other.eml", BODY.replace("7654321", "7654322"))
            args = [temp, "--output-dir", temp, "--payment-account", "負債:サンプルカード"]
            self.assertEqual(0, amazonpay.main(args))
            self.assertIn("transactions=2 duplicate_messages=1", stdout.getvalue())
            output, = root.glob("*.txn")
            txn = output.read_text(encoding="utf-8")
            self.assertEqual(1, txn.count("Amazon Pay注文番号: P01-1234567-7654321"))
            self.assertEqual(1, txn.count("Amazon Pay注文番号: P01-1234567-7654322"))
            self.assertIn("2026-01-02  'サンプル販売店", txn)
            self.assertIn("費用:未設定  1000 JPY", txn)
            self.assertIn("負債:サンプルカード  -1000 JPY", txn)

    def test_conflicting_copies_do_not_generate_txn(self) -> None:
        with tempfile.TemporaryDirectory() as temp, redirect_stderr(io.StringIO()) as stderr:
            root = Path(temp)
            write_eml(root / "first.eml", BODY)
            write_eml(root / "changed.eml", BODY.replace("1,000", "1,200"))
            self.assertEqual(2, amazonpay.main([temp, "--output-dir", temp]))
            self.assertIn("注文番号が同じメールの請求内容が一致しません", stderr.getvalue())
            self.assertEqual([], list(root.glob("*.txn")))

    def test_rejects_disagreement_between_completed_and_billed_amounts(self) -> None:
        changed = BODY.replace("ご請求金額           ￥1,000", "ご請求金額           ￥1,200")
        with self.assertRaisesRegex(amazonpay.AmazonPayTxnError, "金額が一致しません"):
            amazonpay.parse_charge(changed, "サンプル販売店")

    def test_generic_defaults_and_configured_accounts(self) -> None:
        charge = amazonpay.parse_charge(BODY, "サンプル販売店")
        default_txn = amazonpay.render_charge(charge, amazonpay.load_settings(None), None, None)
        self.assertIn("'サンプル販売店\n", default_txn)
        self.assertIn("費用:未設定  1000 JPY", default_txn)
        self.assertIn("負債:クレジットカード  -1000 JPY", default_txn)

        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
            root = Path(temp)
            write_eml(root / "sample.eml", BODY)
            config = root / "config.json"
            config.write_text(json.dumps({
                "merchant_rules": {
                    "サンプル販売店": {"transaction_name": "書籍購入", "expense_account": "費用:書籍"},
                },
                "payment_accounts": {"VISA **** 0000": "負債:サンプルカード"},
            }), encoding="utf-8")
            args = [temp, "--config", str(config), "--output-dir", temp, "--expense-account", "費用:資料"]
            self.assertEqual(0, amazonpay.main(args))
            output, = root.glob("*.txn")
            txn = output.read_text(encoding="utf-8")
            self.assertIn("'書籍購入\n", txn)
            self.assertIn("費用:資料  1000 JPY", txn)
            self.assertIn("負債:サンプルカード  -1000 JPY", txn)
