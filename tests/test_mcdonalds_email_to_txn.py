from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import EmailMessage
from pathlib import Path

from bokiccio_poc import mcdonalds_email_to_txn as mcdonalds


RECEIPT_HTML = """
<table>
  <tr><td>ご注文日時 ：</td><td>2026/01/15 12:34:56</td></tr>
  <tr><td>店舗名 ：</td><td>テスト店</td></tr>
</table>
<table>
  <tr><th>数量</th><th></th><th>品目</th><th>価格</th></tr>
  <tr><td>2</td><td></td><td>セット</td><td>¥1,000</td></tr>
  <tr><td></td><td></td><td>セットの付け合わせ</td><td></td></tr>
  <tr><td>1</td><td>＊</td><td>単品</td><td>¥300</td></tr>
  <tr><td></td><td></td><td>合計</td><td>¥1,300</td></tr>
  <tr><td></td><td></td><td>10%対象</td><td>¥1,000</td></tr>
  <tr><td></td><td></td><td>（内消費税</td><td>¥90）</td></tr>
  <tr><td></td><td></td><td>8%対象</td><td>¥300</td></tr>
  <tr><td></td><td></td><td>（内消費税</td><td>¥22）</td></tr>
</table>
<table><tr><td>ご請求金額 ：</td><td>¥1,300</td></tr></table>
"""


def email_with_receipt(html: str = RECEIPT_HTML) -> EmailMessage:
    message = EmailMessage()
    message["From"] = f"日本マクドナルド <{mcdonalds.TARGET_SENDER}>"
    message["Subject"] = mcdonalds.TARGET_SUBJECT
    message["Message-ID"] = "<sample@example.com>"
    message.set_content(html, subtype="html")
    return message


class McDonaldsEmailToTxnTest(unittest.TestCase):
    def test_renders_tax_rates_and_quantity_from_html(self) -> None:
        receipt = mcdonalds.parse_receipt(email_with_receipt())
        self.assertEqual(
            "2026-01-15  'マクドナルド テスト店\n"
            "    費用:食費:外食  1000 JPY    ; セット ×2\n"
            "    費用:食費:外食  300 JPY    ; 単品\n"
            "    費用:税金:消費税:税率10％  90 JPY\n"
            "    費用:税金:消費税:税率8％  22 JPY\n"
            "    費用:その他:内税  -112 JPY\n"
            "    資産:現金  -1300 JPY\n",
            mcdonalds.render_transaction(receipt, mcdonalds.DEFAULT_EXPENSE_ACCOUNT, "資産:現金"),
        )

    def test_records_only_successful_receipt_and_skips_same_message_at_new_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(temp)
            output = root / "output"
            source = root / "receipt.eml"
            args = [str(source), "--output-dir", str(output)]
            state_path = output / ".mcdonalds-email-to-txn-state.json"
            source.write_bytes(email_with_receipt(RECEIPT_HTML.replace("¥1,300", "¥1,400")).as_bytes())
            self.assertEqual(mcdonalds.main(args), 2)
            self.assertFalse(state_path.exists())
            self.assertEqual(list(output.glob("*.txn")), [])

            source.write_bytes(email_with_receipt().as_bytes())
            self.assertEqual(mcdonalds.main(args), 0)
            outputs = list(output.glob("*.txn"))
            self.assertEqual(len(outputs), 1)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["processed"]["message-id:<sample@example.com>"]["output"], str(outputs[0]))
            self.assertIsNone(state["pending"])

            copy = root / "copy.eml"
            copy.write_bytes(source.read_bytes())
            self.assertEqual(mcdonalds.main([str(copy), "--output-dir", str(output)]), 0)
            self.assertEqual(list(output.glob("*.txn")), outputs)


if __name__ == "__main__":
    unittest.main()
