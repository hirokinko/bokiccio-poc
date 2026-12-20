from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import EmailMessage
from pathlib import Path

from bokiccio_poc import yodobashi_email_to_txn as yodobashi


ITEM_A = "・「サンプル菓子A」\n\n合計 2 点 600 円"
ITEM_B = "・「サンプル菓子B」\n\n合計 1 点 300 円"
BODY = f"""【ご注文番号】 1234567890
・ご注文日　　　　　　　　　2026年01月02日
【ご注文金額】今回のお買い物合計金額 1,000 円
・ゴールドポイントでのお支払い 250 円
・クレジットカードでのお支払い 750 円
・今回の還元ゴールドポイント数 42 ポイント
【ご注文商品】
{ITEM_A}

{ITEM_B}
・配達料金： 100 円
【お支払方法】クレジットカード
"""


def write_eml(path: Path, body: str, message_id: str) -> None:
    message = EmailMessage()
    message["From"] = yodobashi.SENDER
    message["Subject"] = "ヨドバシ・ドット・コム：ご注文ありがとうございます"
    message["Message-ID"] = message_id
    message.set_content(body)
    path.write_bytes(message.as_bytes())


class YodobashiEmailToTxnTest(unittest.TestCase):
    def test_merges_reordered_copies_but_keeps_distinct_orders(self) -> None:
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()) as stdout:
            root = Path(temp)
            write_eml(root / "first.eml", BODY, "<first@example.invalid>")
            reordered = BODY.replace(f"{ITEM_A}\n\n{ITEM_B}", f"{ITEM_B}\n\n{ITEM_A}")
            write_eml(root / "reordered.eml", reordered, "<reordered@example.invalid>")
            write_eml(root / "other.eml", BODY.replace("1234567890", "1234567891"), "<other@example.invalid>")
            self.assertEqual(0, yodobashi.main([temp, "--output-dir", temp]))
            self.assertIn("transactions=2 duplicate_messages=1", stdout.getvalue())
            output, = root.glob("*.txn")
            txn = output.read_text()
            self.assertEqual(1, txn.count("ヨドバシ注文番号: 1234567890"))
            self.assertEqual(1, txn.count("ヨドバシ注文番号: 1234567891"))
            self.assertIn("600 JPY  ; サンプル菓子A ×2", txn)
            self.assertIn("100 JPY  ; 配達料金", txn)
            self.assertIn("-250 JPY  ; ゴールドポイント", txn)
            self.assertIn("-750 JPY", txn)

    def test_conflicting_copies_do_not_generate_txn(self) -> None:
        with tempfile.TemporaryDirectory() as temp, redirect_stderr(io.StringIO()) as stderr:
            root = Path(temp)
            write_eml(root / "first.eml", BODY, "<first@example.invalid>")
            changed = BODY.replace("250 円", "200 円").replace("750 円", "800 円")
            write_eml(root / "changed.eml", changed, "<changed@example.invalid>")
            self.assertEqual(2, yodobashi.main([temp, "--output-dir", temp]))
            self.assertIn("注文番号が同じメールの明細が一致しません", stderr.getvalue())
            self.assertEqual([], list(root.glob("*.txn")))

    def test_rejects_unbalanced_amounts(self) -> None:
        for old, new in (("750 円", "749 円"), ("600 円", "599 円")):
            with self.subTest(old=old), self.assertRaises(yodobashi.YodobashiTxnError):
                yodobashi.parse_order(BODY.replace(old, new))
