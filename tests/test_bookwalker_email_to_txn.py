from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from bokiccio_poc.bookwalker_email_to_txn import (
    BookwalkerSettings,
    BookwalkerTxnError,
    TitleRule,
    find_eml_files,
    load_settings,
    parse_purchase_text,
    read_purchases,
    render_transactions,
)


def purchase_body(
    *,
    items: list[tuple[str, int]] | None = None,
    subtotal: int = 1000,
    tax: int = 100,
    total: int = 1100,
    coin: int = 0,
    payment: int = 1100,
    payment_method: str = "クレジットカード",
) -> str:
    items = items or [("定期刊行物A 2026年1号", 1000)]
    lines = ["【ご注文内容】"]
    for title, price in items:
        lines.extend((f"■商品名 : {title}", f"■価格 : {price:,}円（+税）"))
    lines.extend(
        (
            f"■商品合計金額 : {subtotal:,}円（+税）",
            f"■消費税額 : {tax:,}円",
            f"■お買い物金額合計 : {total:,}円",
            f"■コイン利用(1コイン=1円) : -{coin:,}円",
            f"■お支払合計 : {payment:,}円",
            "■決済日時 : 2026/01/02 03:04",
            f"■お支払い方法 : {payment_method}",
            "↓ English ↓",
            "■Title : duplicated English title",
        )
    )
    return "\n".join(lines)


def eml_bytes(
    body: str,
    *,
    subject: str = (
        "[BOOK☆WALKER] 予約作品 お支払い完了のお知らせ / "
        "Order Confirmation for Pre-ordered eBooks/Subscribed Series"
    ),
    sender: str = '"BOOK☆WALKER" <noreply@bookwalker.jp>',
    message_id: str = "<bookwalker-1@example.invalid>",
) -> bytes:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = "recipient@example.invalid"
    message["Message-ID"] = message_id
    message.set_content(body)
    return message.as_bytes()


class BookwalkerEmailToTxnTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = BookwalkerSettings(
            transaction_name="Bookwalker",
            default_expense_account="費用:電子書籍",
            tax_account="費用:消費税",
            coin_account="費用:ポイント利用",
            payment_accounts={"クレジットカード": "負債:決済サービス"},
            title_rules=(
                TitleRule(
                    starts_with=("定期刊行物A",),
                    account="費用:定期購入:電子書籍",
                    display_name="定期刊行物A",
                ),
                TitleRule(
                    starts_with=("定期刊行物B ",),
                    account="費用:定期購入:電子書籍",
                    display_name="定期刊行物B",
                ),
            ),
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _write_eml(self, name: str, content: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_parses_target_email_and_renders_transaction(self) -> None:
        source = self._write_eml("nested/purchase.eml", eml_bytes(purchase_body()))

        result = read_purchases(find_eml_files([self.root]), self.settings)

        self.assertEqual(1, result.selected_messages)
        self.assertEqual(1, len(result.purchases))
        self.assertEqual(source.resolve(), result.purchases[0].source)
        self.assertEqual(
            "2026-01-02  'Bookwalker\n"
            "    費用:定期購入:電子書籍  1000 JPY  ; 定期刊行物A\n"
            "    費用:消費税  100 JPY\n"
            "    負債:決済サービス  -1100 JPY\n",
            render_transactions(result.purchases, self.settings),
        )

    def test_card_purchase_without_settlement_date_uses_purchase_date(self) -> None:
        body = purchase_body().replace("決済日時 : 2026/01/02 03:04", "購入日時 : 2026/01/03 01:02")
        source = self._write_eml("card.eml", eml_bytes(body, subject="[BOOK☆WALKER] お支払い完了のお知らせ"))
        result = read_purchases([source], self.settings)
        purchase = result.purchases[0]
        self.assertEqual(datetime(2026, 1, 3, 1, 2), purchase.purchased_at)
        self.assertEqual(1100, purchase.payment)
        rendered = render_transactions(result.purchases, self.settings)
        self.assertIn("2026-01-03  'Bookwalker\n    ; デポジットの可能性あり（購入日時で記録）\n", rendered)

        both_dates = body.replace("■購入日時", "■決済日時 : 2026/01/04 02:03\n■購入日時")
        purchase = parse_purchase_text(both_dates, source, self.settings)
        self.assertEqual(datetime(2026, 1, 4, 2, 3), purchase.purchased_at)
        self.assertNotIn("デポジット", render_transactions([purchase], self.settings))

        invalid = (
            (body.replace("2026/01/03 01:02", "invalid"), "購入日時を解釈できません"),
            (body.replace("■購入日時 : 2026/01/03 01:02\n", ""), "決済日時"),
            (body.replace("クレジットカード", "PayPal"), "決済日時"),
        )
        for invalid_body, error in invalid:
            with self.subTest(error=error):
                with self.assertRaisesRegex(BookwalkerTxnError, error):
                    parse_purchase_text(invalid_body, source, self.settings)

    def test_renders_multiple_items_and_coin_usage(self) -> None:
        body = purchase_body(
            items=[("電子書籍A", 600), ("電子書籍B", 400)],
            subtotal=1000,
            tax=100,
            total=1100,
            coin=250,
            payment=850,
        )

        purchase = parse_purchase_text(body, Path("purchase.eml"), self.settings)
        rendered = render_transactions([purchase], self.settings)

        self.assertIn("費用:電子書籍  600 JPY  ; 電子書籍A", rendered)
        self.assertIn("費用:電子書籍  400 JPY  ; 電子書籍B", rendered)
        self.assertIn("費用:ポイント利用  -250 JPY", rendered)
        self.assertIn("負債:決済サービス  -850 JPY", rendered)

    def test_ignores_non_target_and_deduplicates_message_id(self) -> None:
        content = eml_bytes(purchase_body())
        self._write_eml("one.eml", content)
        self._write_eml("two.eml", content)
        self._write_eml(
            "advertisement.eml",
            eml_bytes(purchase_body(), subject="[BOOK☆WALKER] キャンペーンのお知らせ"),
        )

        result = read_purchases(find_eml_files([self.root]), self.settings)

        self.assertEqual(1, len(result.purchases))
        self.assertEqual(1, result.duplicate_messages)
        self.assertEqual(1, result.ignored_messages)

    def test_title_rule_does_not_match_keyword_in_middle(self) -> None:
        purchase = parse_purchase_text(
            purchase_body(items=[("作品名に定期刊行物Bを含む単行本", 1000)]),
            Path("purchase.eml"),
            self.settings,
        )

        self.assertEqual("費用:電子書籍", purchase.items[0].account)

    def test_rejects_inconsistent_totals_and_unknown_payment_method(self) -> None:
        with self.assertRaisesRegex(BookwalkerTxnError, "商品価格の合計"):
            parse_purchase_text(
                purchase_body(subtotal=1001, total=1101, payment=1101),
                Path("bad-total.eml"),
                self.settings,
            )
        with self.assertRaisesRegex(BookwalkerTxnError, "設定にない支払方法"):
            parse_purchase_text(
                purchase_body(payment_method="PayPal"),
                Path("unknown-payment.eml"),
                self.settings,
            )

    def test_rejects_missing_field_in_target_message(self) -> None:
        body = purchase_body().replace("■消費税額 : 100円\n", "")
        source = self._write_eml("incomplete.eml", eml_bytes(body))

        with self.assertRaisesRegex(BookwalkerTxnError, "項目が不足"):
            read_purchases([source], self.settings)

    def test_loads_custom_config_and_default_config_matches_ledger(self) -> None:
        custom = self.root / "config.json"
        custom.write_text(
            json.dumps(
                {
                    "version": 1,
                    "transaction_name": "CUSTOM",
                    "default_expense_account": "費用:既定",
                    "tax_account": "費用:税",
                    "coin_account": "費用:コイン",
                    "payment_accounts": {"カード": "負債:カード"},
                    "title_rules": [
                        {"starts_with": ["本", "書籍"], "account": "費用:本", "display_name": "本"}
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        settings = load_settings(custom)
        defaults = load_settings()

        self.assertEqual("負債:カード", settings.payment_accounts["カード"])
        self.assertEqual(("本", "書籍"), settings.title_rules[0].starts_with)
        self.assertEqual("費用:電子書籍", defaults.default_expense_account)
        self.assertEqual(
            "負債:クレジットカード",
            defaults.payment_accounts["クレジットカード"],
        )
        self.assertEqual(0, len(defaults.title_rules))


if __name__ == "__main__":
    unittest.main()
