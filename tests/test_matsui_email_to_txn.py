from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path

from bokiccio_poc.matsui_email_to_txn import (
    MatsuiSettings,
    MatsuiTrade,
    MatsuiTxnError,
    find_eml_files,
    load_settings,
    output_path,
    read_trades,
    render_transactions,
    write_new_file,
)


HEADERS = (
    "銘柄名",
    "売買",
    "口座区分",
    "決済区分",
    "約定単価",
    "取引数量",
    "受渡金額",
    "取引成立日",
    "受渡日",
)


def trade_html(rows: list[tuple[str, ...]]) -> str:
    values = ["■取引成立銘柄", *HEADERS]
    for row in rows:
        values.extend(row)
    values.append("約定単価は、1万口あたりの金額となります。")
    return "<html><body>" + "".join(f"<div>{value}</div>" for value in values) + "</body></html>"


def eml_bytes(
    *,
    subject: str = "【投資信託】取引成立のお知らせ",
    sender: str = "松井証券 <from@fund.matsui.co.jp>",
    message_id: str = "<example-1@example.invalid>",
    html: str,
) -> bytes:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = "recipient@example.invalid"
    message["Message-ID"] = message_id
    message.set_content("HTMLメールです。")
    message.add_alternative(html, subtype="html")
    return message.as_bytes()


class MatsuiEmailToTxnTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = MatsuiSettings(
            transaction_name="証券取引",
            credit_account="資産:証券:購入予定",
            transaction_unit="口",
            currency="JPY",
            debit_accounts={
                "Sample Fund A": "資産:証券:ファンドA",
                "Sample Fund B": "資産:証券:ファンドB",
            },
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _write_eml(self, name: str, content: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_reads_target_message_and_renders_quantity_conversion(self) -> None:
        html = trade_html(
            [
                (
                    "Ｓａｍｐｌｅ Ｆｕｎｄ Ａ",
                    "買",
                    "NISA",
                    "現金",
                    "10,641円",
                    "483口",
                    "513円",
                    "2026/08/12",
                    "2026/08/18",
                ),
                (
                    "Ｓａｍｐｌｅ Ｆｕｎｄ Ｂ",
                    "買",
                    "NISA",
                    "現金",
                    "8,453円",
                    "1,781口",
                    "1,505円",
                    "2026/08/12",
                    "2026/08/17",
                ),
            ]
        )
        target = self._write_eml("nested/target.eml", eml_bytes(html=html))

        result = read_trades(find_eml_files([self.root]), self.settings)

        self.assertEqual(1, result.selected_messages)
        self.assertEqual(2, len(result.trades))
        self.assertEqual(483, result.trades[0].quantity)
        self.assertEqual(513, result.trades[0].settlement_amount)
        self.assertEqual(target.resolve(), result.trades[0].source)
        self.assertEqual(
            "2026-08-12  '証券取引\n"
            "    資産:証券:ファンドA  483 口 = 513 JPY\n"
            "    資産:証券:ファンドB  1781 口 = 1505 JPY\n"
            "    資産:証券:購入予定\n",
            render_transactions(result.trades, self.settings),
        )

    def test_ignores_non_target_subject_and_sender(self) -> None:
        html = trade_html([])
        self._write_eml(
            "schedule.eml",
            eml_bytes(subject="【投資信託】積立予定のお知らせ", html=html),
        )
        self._write_eml(
            "advertisement.eml",
            eml_bytes(
                subject="キャンペーンのお知らせ",
                sender="松井証券 <information@matsui.co.jp>",
                message_id="<example-2@example.invalid>",
                html=html,
            ),
        )

        result = read_trades(find_eml_files([self.root]), self.settings)

        self.assertEqual([], result.trades)
        self.assertEqual(0, result.selected_messages)
        self.assertEqual(2, result.ignored_messages)

    def test_deduplicates_message_id(self) -> None:
        html = trade_html(
            [
                (
                    "Sample Fund A",
                    "買",
                    "NISA",
                    "現金",
                    "10,000円",
                    "100口",
                    "100円",
                    "2026/08/12",
                    "2026/08/18",
                )
            ]
        )
        content = eml_bytes(html=html)
        self._write_eml("one.eml", content)
        self._write_eml("two.eml", content)

        result = read_trades(find_eml_files([self.root]), self.settings)

        self.assertEqual(1, len(result.trades))
        self.assertEqual(1, result.duplicate_messages)

    def test_groups_different_messages_by_trade_date(self) -> None:
        row = (
            "Sample Fund A",
            "買",
            "NISA",
            "現金",
            "10,000円",
            "100口",
            "100円",
            "2026/08/12",
            "2026/08/18",
        )
        self._write_eml("one.eml", eml_bytes(html=trade_html([row])))
        self._write_eml(
            "two.eml",
            eml_bytes(message_id="<example-2@example.invalid>", html=trade_html([row])),
        )

        result = read_trades(find_eml_files([self.root]), self.settings)
        rendered = render_transactions(result.trades, self.settings)

        self.assertEqual(1, rendered.count("2026-08-12  '証券取引"))
        self.assertEqual(2, rendered.count("100 口 = 100 JPY"))

    def test_loads_custom_config_and_preserves_account_punctuation(self) -> None:
        config = self.root / "settings.json"
        config.write_text(
            json.dumps(
                {
                    "version": 1,
                    "transaction_name": "CUSTOM",
                    "credit_account": "資産:証券:（相手）",
                    "transaction_unit": "units",
                    "currency": "USD",
                    "debit_accounts": {"Ｆｕｎｄ   Ａ": "資産:証券:（借方）"},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        settings = load_settings(config)

        self.assertEqual("資産:証券:（相手）", settings.credit_account)
        self.assertEqual({"Fund A": "資産:証券:（借方）"}, settings.debit_accounts)
        self.assertEqual("units", settings.transaction_unit)
        self.assertEqual("USD", settings.currency)

    def test_default_config_matches_existing_ledger_accounts(self) -> None:
        settings = load_settings()
        self.assertEqual("証券取引", settings.transaction_name)
        self.assertEqual("資産:証券口座:買付余力", settings.credit_account)
        self.assertEqual("口", settings.transaction_unit)
        self.assertEqual("JPY", settings.currency)
        self.assertEqual(2, len(settings.debit_accounts))
        self.assertEqual(
            "資産:証券口座:投資信託:ファンドA",
            settings.debit_accounts["Sample Fund A"],
        )

    def test_rejects_unknown_fund_and_unsupported_sale(self) -> None:
        unknown = (
            "UNKNOWN FUND",
            "買",
            "NISA",
            "現金",
            "10,000円",
            "100口",
            "100円",
            "2026/08/12",
            "2026/08/18",
        )
        self._write_eml("unknown.eml", eml_bytes(html=trade_html([unknown])))
        with self.assertRaisesRegex(MatsuiTxnError, "設定にない銘柄"):
            read_trades(find_eml_files([self.root]), self.settings)

        sale = list(unknown)
        sale[0] = "Sample Fund A"
        sale[1] = "売"
        (self.root / "unknown.eml").write_bytes(eml_bytes(html=trade_html([tuple(sale)])))
        with self.assertRaisesRegex(MatsuiTxnError, "買付以外"):
            read_trades(find_eml_files([self.root]), self.settings)

    def test_rejects_incomplete_table_and_invalid_config(self) -> None:
        broken = "<html><body><div>■取引成立銘柄</div><div>銘柄名</div></body></html>"
        self._write_eml("broken.eml", eml_bytes(html=broken))
        with self.assertRaisesRegex(MatsuiTxnError, "見出し"):
            read_trades(find_eml_files([self.root]), self.settings)

        config = self.root / "invalid.json"
        config.write_text('{"version": 1, "debit_accounts": {}}', encoding="utf-8")
        with self.assertRaisesRegex(MatsuiTxnError, "debit_accounts"):
            load_settings(config)

    def test_output_name_and_existing_file_protection(self) -> None:
        path = output_path(self.root, datetime(2026, 8, 14, 12, 34, 56))
        self.assertEqual(self.root / "Matsui-20260814-123456.txn", path)
        write_new_file(path, "transaction\n")
        self.assertEqual("transaction\n", path.read_text(encoding="utf-8"))
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        with self.assertRaisesRegex(MatsuiTxnError, "既に存在"):
            write_new_file(path, "replacement\n")
        self.assertEqual("transaction\n", path.read_text(encoding="utf-8"))

    def test_render_sorts_transactions_by_date(self) -> None:
        later = MatsuiTrade(
            date(2026, 8, 13), "fund", "資産:証券:ファンドA", 20, 200, self.root, 0
        )
        earlier = MatsuiTrade(
            date(2026, 8, 12), "fund", "資産:証券:ファンドA", 10, 100, self.root, 0
        )
        rendered = render_transactions([later, earlier], self.settings)
        self.assertLess(rendered.index("2026-08-12"), rendered.index("2026-08-13"))


if __name__ == "__main__":
    unittest.main()
