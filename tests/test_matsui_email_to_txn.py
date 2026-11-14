from __future__ import annotations

import json
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from bokiccio_poc.matsui_email_to_txn import (
    MatsuiSettings,
    MatsuiTrade,
    MatsuiTxnError,
    exclusive_state_lock,
    find_eml_files,
    load_settings,
    main,
    output_path,
    read_trades,
    render_transactions,
    save_import_state,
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
    message_id: str | None = "<example-1@example.invalid>",
    html: str,
) -> bytes:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = "recipient@example.invalid"
    if message_id is not None:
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
            credit_account="資産:証券口座:買付余力",
            transaction_unit="口",
            currency="JPY",
            debit_accounts={
                ("NISA", "現金", "Sample Fund A"):
                    "資産:証券口座:投資信託:ファンドA",
                ("NISA", "現金", "Sample Fund B"):
                    "資産:証券口座:投資信託:ファンドB",
            },
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _write_eml(self, name: str, content: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _single_trade_html(self) -> str:
        return trade_html(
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

    def _main_args(self, input_path: Path) -> tuple[list[str], Path, Path]:
        output_dir = self.root / "output"
        state_path = output_dir / "state.json"
        return (
            [
                str(input_path),
                "--output-dir",
                str(output_dir),
                "--state",
                str(state_path),
            ],
            output_dir,
            state_path,
        )

    def test_reads_target_message_and_renders_quantity_conversion(self) -> None:
        html = trade_html(
            [
                (
                    "Ｓａｍｐｌｅ Ｆｕｎｄ Ａ",
                    "買",
                    "NISA",
                    "現金",
                    "10,200円",
                    "100口",
                    "102円",
                    "2026/08/12",
                    "2026/08/18",
                ),
                (
                    "Ｓａｍｐｌｅ Ｆｕｎｄ Ｂ",
                    "買",
                    "NISA",
                    "現金",
                    "12,000円",
                    "250口",
                    "300円",
                    "2026/08/12",
                    "2026/08/17",
                ),
            ]
        )
        target = self._write_eml("nested/target.eml", eml_bytes(html=html))

        result = read_trades(find_eml_files([self.root]), self.settings)

        self.assertEqual(1, result.selected_messages)
        self.assertEqual(2, len(result.trades))
        self.assertEqual(100, result.trades[0].quantity)
        self.assertEqual(102, result.trades[0].settlement_amount)
        self.assertEqual(target.resolve(), result.trades[0].source)
        self.assertEqual(
            "2026-08-12  '証券取引\n"
            "    資産:証券口座:投資信託:ファンドA  100 口 = 102 JPY\n"
            "    資産:証券口座:投資信託:ファンドB  250 口 = 300 JPY\n"
            "    資産:証券口座:買付余力\n",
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

    def test_uses_content_hash_when_message_id_is_missing(self) -> None:
        content = eml_bytes(message_id=None, html=self._single_trade_html())
        path = self._write_eml("without-id.eml", content)

        first = read_trades([path], self.settings)
        second = read_trades([path], self.settings, set(first.selected_identities))

        self.assertEqual(1, first.selected_messages)
        self.assertTrue(first.selected_identities[0].startswith("sha256:"))
        self.assertEqual(1, second.processed_messages)
        self.assertEqual([], second.trades)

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
        self.assertEqual(
            {("NISA", "現金", "Fund A"): "資産:証券:（借方）"},
            settings.debit_accounts,
        )
        self.assertEqual("units", settings.transaction_unit)
        self.assertEqual("USD", settings.currency)

    def test_default_config_matches_anonymous_accounts(self) -> None:
        settings = load_settings()
        self.assertEqual("証券取引", settings.transaction_name)
        self.assertEqual("資産:証券口座:買付余力", settings.credit_account)
        self.assertEqual("口", settings.transaction_unit)
        self.assertEqual("JPY", settings.currency)
        self.assertEqual(6, len(settings.debit_accounts))
        self.assertEqual(
            "資産:証券口座:投資信託:ファンドA",
            settings.debit_accounts[("NISA", "現金", "Sample Fund A")],
        )
        self.assertEqual(
            "資産:証券口座:特定:投資信託:ファンドA",
            settings.debit_accounts[("特定", "ポイント", "Sample Fund A")],
        )

    def test_routes_same_fund_by_account_and_settlement_type(self) -> None:
        fund_name = "Sample Fund A"
        settings = MatsuiSettings(
            transaction_name="証券取引",
            credit_account="資産:証券口座:買付余力",
            transaction_unit="口",
            currency="JPY",
            debit_accounts={
                ("NISA", "現金", fund_name): "資産:証券口座:NISA:ファンドA",
                ("特定", "ポイント", fund_name): "資産:証券口座:特定:ファンドA",
            },
        )
        common = (
            fund_name,
            "買",
            "10,000円",
            "100口",
            "100円",
            "2026/08/12",
            "2026/08/18",
        )
        html = trade_html(
            [
                (common[0], common[1], "NISA", "現金", *common[2:]),
                (common[0], common[1], "特定", "ポイント", *common[2:]),
            ]
        )
        self._write_eml("mixed.eml", eml_bytes(html=html))

        result = read_trades(find_eml_files([self.root]), settings)

        self.assertEqual(
            ["資産:証券口座:NISA:ファンドA", "資産:証券口座:特定:ファンドA"],
            [trade.debit_account for trade in result.trades],
        )

    def test_rejects_unconfigured_account_and_settlement_type(self) -> None:
        row = (
            "Sample Fund A",
            "買",
            "特定",
            "現金",
            "10,000円",
            "100口",
            "100円",
            "2026/08/12",
            "2026/08/18",
        )
        self._write_eml("unsupported.eml", eml_bytes(html=trade_html([row])))

        with self.assertRaisesRegex(
            MatsuiTxnError, "設定にない銘柄または取引条件.*口座区分='特定'.*決済区分='現金'"
        ):
            read_trades(find_eml_files([self.root]), self.settings)

    def test_rejects_invalid_or_duplicate_additional_account_rules(self) -> None:
        base_config = {
            "version": 1,
            "transaction_name": "CUSTOM",
            "credit_account": "資産:証券口座:買付余力",
            "transaction_unit": "口",
            "currency": "JPY",
            "debit_accounts": {"Fund A": "資産:証券:NISA:Fund A"},
        }
        config = self.root / "settings.json"
        invalid = dict(base_config, additional_debit_accounts={})
        config.write_text(json.dumps(invalid), encoding="utf-8")
        with self.assertRaisesRegex(MatsuiTxnError, "additional_debit_accounts は配列"):
            load_settings(config)

        duplicate = dict(
            base_config,
            additional_debit_accounts=[
                {
                    "account_type": "ＮＩＳＡ",
                    "settlement_type": "現金",
                    "fund_name": "Ｆｕｎｄ   Ａ",
                    "debit_account": "資産:証券:重複",
                }
            ],
        )
        config.write_text(json.dumps(duplicate, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(MatsuiTxnError, "重複する取引条件"):
            load_settings(config)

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
            date(2026, 8, 13), "fund", "資産:証券口座:投資信託:ファンドA", 20, 200, self.root, 0
        )
        earlier = MatsuiTrade(
            date(2026, 8, 12), "fund", "資産:証券口座:投資信託:ファンドA", 10, 100, self.root, 0
        )
        rendered = render_transactions([later, earlier], self.settings)
        self.assertLess(rendered.index("2026-08-12"), rendered.index("2026-08-13"))

    def test_main_records_processed_message_and_skips_future_copies(self) -> None:
        mail_dir = self.root / "mail"
        content = eml_bytes(html=self._single_trade_html())
        self._write_eml("mail/one.eml", content)
        args, output_dir, state_path = self._main_args(mail_dir)

        first_stdout = io.StringIO()
        with redirect_stdout(first_stdout):
            self.assertEqual(0, main(args))

        state = json.loads(state_path.read_text(encoding="utf-8"))
        identity = "message-id:<example-1@example.invalid>"
        self.assertIn(identity, state["processed"])
        self.assertIsNone(state["pending"])
        self.assertEqual(0o600, state_path.stat().st_mode & 0o777)
        self.assertEqual(1, len(list(output_dir.glob("Matsui-*.txn"))))

        self._write_eml("mail/copy.eml", content)
        second_stdout = io.StringIO()
        with redirect_stdout(second_stdout):
            self.assertEqual(0, main(args))

        self.assertIn("processed_messages=2", second_stdout.getvalue())
        self.assertIn("output=-", second_stdout.getvalue())
        self.assertEqual(1, len(list(output_dir.glob("Matsui-*.txn"))))

    def test_mark_existing_registers_without_creating_txn(self) -> None:
        mail_dir = self.root / "mail"
        self._write_eml("mail/one.eml", eml_bytes(html=self._single_trade_html()))
        args, output_dir, state_path = self._main_args(mail_dir)

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(0, main([*args, "--mark-existing"]))

        state = json.loads(state_path.read_text(encoding="utf-8"))
        record = state["processed"]["message-id:<example-1@example.invalid>"]
        self.assertIsNone(record["output"])
        self.assertIn("MARKED messages=1", stdout.getvalue())
        self.assertEqual([], list(output_dir.glob("Matsui-*.txn")))

        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, main(args))
        self.assertEqual([], list(output_dir.glob("Matsui-*.txn")))

    def test_pending_retries_after_txn_write_failure(self) -> None:
        mail_dir = self.root / "mail"
        self._write_eml("mail/one.eml", eml_bytes(html=self._single_trade_html()))
        args, output_dir, state_path = self._main_args(mail_dir)

        with patch(
            "bokiccio_poc.matsui_email_to_txn.write_new_file",
            side_effect=MatsuiTxnError("simulated write failure"),
        ):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(2, main(args))

        failed_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIsNotNone(failed_state["pending"])
        self.assertEqual({}, failed_state["processed"])
        self.assertEqual([], list(output_dir.glob("Matsui-*.txn")))

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(0, main(args))

        recovered_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIsNone(recovered_state["pending"])
        self.assertEqual(1, len(recovered_state["processed"]))
        self.assertEqual(1, len(list(output_dir.glob("Matsui-*.txn"))))
        self.assertIn("RECOVERED messages=1", stdout.getvalue())

    def test_pending_recovers_after_commit_state_failure_without_duplicate(self) -> None:
        mail_dir = self.root / "mail"
        self._write_eml("mail/one.eml", eml_bytes(html=self._single_trade_html()))
        args, output_dir, state_path = self._main_args(mail_dir)
        save_calls = 0

        def fail_second_save(path, state):
            nonlocal save_calls
            save_calls += 1
            if save_calls == 2:
                raise OSError("simulated state failure")
            save_import_state(path, state)

        with patch("bokiccio_poc.matsui_email_to_txn.save_import_state", side_effect=fail_second_save):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(2, main(args))

        failed_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIsNotNone(failed_state["pending"])
        self.assertEqual(1, len(list(output_dir.glob("Matsui-*.txn"))))

        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, main(args))

        recovered_state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIsNone(recovered_state["pending"])
        self.assertEqual(1, len(recovered_state["processed"]))
        self.assertEqual(1, len(list(output_dir.glob("Matsui-*.txn"))))

    def test_pending_rejects_mismatched_existing_output(self) -> None:
        mail_dir = self.root / "mail"
        self._write_eml("mail/one.eml", eml_bytes(html=self._single_trade_html()))
        args, _output_dir, state_path = self._main_args(mail_dir)

        with patch(
            "bokiccio_poc.matsui_email_to_txn.write_new_file",
            side_effect=MatsuiTxnError("simulated write failure"),
        ):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(2, main(args))
        state = json.loads(state_path.read_text(encoding="utf-8"))
        pending_output = Path(state["pending"]["output"])
        pending_output.parent.mkdir(parents=True, exist_ok=True)
        pending_output.write_text("different\n", encoding="utf-8")

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(2, main(args))

        self.assertIn("保留中の出力内容が一致しません", stderr.getvalue())
        self.assertEqual("different\n", pending_output.read_text(encoding="utf-8"))

    def test_rejects_invalid_state_and_overlapping_run(self) -> None:
        mail_dir = self.root / "mail"
        self._write_eml("mail/one.eml", eml_bytes(html=self._single_trade_html()))
        args, _output_dir, state_path = self._main_args(mail_dir)
        state_path.parent.mkdir(parents=True)
        state_path.write_text(
            '{"version": 999, "processed": {}, "pending": null}',
            encoding="utf-8",
        )

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(2, main(args))
        self.assertIn("状態ファイルのversionが不正", stderr.getvalue())

        lock_path = state_path.with_name(f"{state_path.name}.lock")
        with exclusive_state_lock(lock_path):
            with self.assertRaisesRegex(MatsuiTxnError, "既に実行中"):
                with exclusive_state_lock(lock_path):
                    self.fail("重複ロックを取得してはいけません")


if __name__ == "__main__":
    unittest.main()
