from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

from bokiccio_poc.googleplay_email_to_txn import (
    GooglePlayTxnError,
    find_eml_files,
    load_settings,
    main,
    parse_purchase_text,
    read_purchases,
    render_transactions,
    write_new_file,
)


ORDER = "GPA.1111-2222-3333-44444"
ITEM = "50コイン (サンプル漫画A-サンプルアプリ)"


def purchase_body() -> str:
    return (
        "Google Play\n\nありがとうございました\n\n"
        "Google Play での Sample Comics A Inc. からの購入が完了しました。\n\n"
        f"注文番号: {ORDER}\n注文日: 2026/11/13 0:05:52 JST\n\n"
        f"アイテム 価格\n\n{ITEM} ￥50\n\n合計: ￥50\n\n"
        "（消費税 ￥5 込み）\n\nお支払い方法:\n\nVisa-0000\n\n"
        "Play ポイントを獲得しました\n+1\n\n"
        "ご不明な点がありましたら、Sample Comics A Inc. にお問い合わせください。\n"
    )


def html_body() -> str:
    # 参考メール同様、ラベルと値の間に改行・span、商品表に余分なtrがあるHTML。
    return (
        "<html><head><style>.unused {content: '合計: ￥999';}</style></head><body>"
        "<div>Google Play での <span>Sample Comics A Inc.</span> からの購入が完了しました。</div>"
        f"<div><b>\n注文番号: </b> {ORDER}<br><b>注文日: </b> 2026/11/13 0:05:52 JST</div>"
        "<table><tr><td>アイテム</td><td>価格</td></tr></table>"
        f"<table><tr><tr><td><span>\n{ITEM}\n</span></td><td>￥50</td></tr></tr></table>"
        "<table><tr><td><span>合計</span>: ￥50</td></tr>"
        "<tr><td>（消費税 ￥5 込み）</td></tr></table>"
        "<table><tr><td>お支払い方法: </td><td><table><tr><td>Visa-0000</td></tr></table></td>"
        "</tr></table><div>Play ポイントを獲得しました</div><div>+1</div>"
        "<script>合計: ￥123</script></body></html>"
    )


def eml_bytes(body: str, *, html: bool = False, **headers: str) -> bytes:
    message = EmailMessage()
    message["From"] = headers.get("sender", "Google Play <googleplay-noreply@google.com>")
    message["Subject"] = headers.get("subject", "Google Play のご注文明細（ご注文: 2026/11/13）")
    message["Message-ID"] = headers.get("message_id", "<googleplay@example.invalid>")
    # 本文の注文日と異なる日付・タイムゾーンをあえて使用する。
    message["Date"] = "Thu, 12 Nov 2026 07:05:55 -0800"
    message.set_content(body, subtype="html" if html else "plain", cte="base64")
    if not html:
        message.add_alternative("<div>plainを優先する</div>", subtype="html")
    return message.as_bytes()


class GooglePlayEmailToTxnTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.settings = load_settings()

    def _write_eml(self, name: str, body: str | None = None, **options: object) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(eml_bytes(purchase_body() if body is None else body, **options))
        return path

    def test_parses_mime_and_renders_existing_piccoma_ledger_shape(self) -> None:
        source = self._write_eml("nested/purchase.EML")
        (self.root / "manifest.json").write_text("{}")
        result = read_purchases(find_eml_files([self.root, source]), self.settings)

        self.assertEqual(1, result.selected_messages)
        self.assertEqual(source.resolve(), result.purchases[0].source)
        self.assertEqual(
            "2026-11-13  'サンプル漫画A\n"
            f"    ; Google Play 注文番号: {ORDER} / Sample Comics A Inc.\n"
            f"    費用:電子書籍  50 JPY  ; {ITEM}\n"
            "    費用:税金:消費税:税率10％  5 JPY\n"
            "    費用:その他:内税  -5 JPY\n"
            "    資産:決済口座  -50 JPY\n",
            render_transactions(result.purchases, self.settings),
        )

    def test_html_only_matches_plain_including_nested_tables(self) -> None:
        plain = self._write_eml("plain.eml")
        html = self._write_eml("html.eml", html_body(), html=True)
        result = read_purchases([plain, html], self.settings)
        self.assertEqual(1, len(result.purchases))
        self.assertEqual(1, result.duplicate_messages)

    def test_multiple_items_wrapped_titles_and_comma_prices(self) -> None:
        body = purchase_body().replace(f"{ITEM} ￥50", "漫画A\n 追加コイン ￥1,000\n書籍B ￥200")
        body = body.replace("合計: ￥50", "合計: ￥1,200").replace("消費税 ￥5", "消費税 ￥109")
        purchase = parse_purchase_text(body, Path("multi.eml"), self.settings)
        self.assertEqual([1000, 200], [item.price for item in purchase.items])
        self.assertEqual("漫画A 追加コイン", purchase.items[0].title)
        rendered = render_transactions([purchase], self.settings)
        self.assertIn("費用:その他:内税  -109 JPY", rendered)
        self.assertIn("決済口座  -1200 JPY", rendered)
        amounts = [int(line.split(" JPY")[0].split()[-1]) for line in rendered.splitlines() if " JPY" in line]
        self.assertEqual(0, sum(amounts))

    def test_ignores_non_target_messages(self) -> None:
        self._write_eml("ad.eml", subject="Google Play キャンペーン")
        self._write_eml("refund.eml", subject="Google Play の払い戻し")
        self._write_eml("other.eml", sender="googleplay-noreply@example.invalid")
        self._write_eml("purchase.eml")
        result = read_purchases(find_eml_files([self.root]), self.settings)
        self.assertEqual(1, result.selected_messages)
        self.assertEqual(3, result.ignored_messages)

    def test_order_deduplication_uses_details_and_sorting_uses_order_date(self) -> None:
        first = self._write_eml("z.eml")
        duplicate = self._write_eml("copy.eml", message_id="<other@example.invalid>")
        later_body = purchase_body().replace(ORDER, "GPA.1111-2222-3333-55555").replace("2026/11/13", "2026/11/14")
        later = self._write_eml("a.eml", later_body)
        result = read_purchases([later, first, duplicate], self.settings)
        self.assertEqual(1, result.duplicate_messages)
        self.assertEqual([13, 14], [p.purchased_at.day for p in result.purchases])

    def test_rejects_conflicting_duplicate_order(self) -> None:
        first = self._write_eml("first.eml")
        for body in (purchase_body().replace("￥50", "￥60"), purchase_body().replace(ITEM, "別の商品")):
            with self.subTest(body=body):
                other = self._write_eml("other.eml", body)
                with self.assertRaisesRegex(GooglePlayTxnError, "同じ注文番号"):
                    read_purchases([first, other], self.settings)

    def test_rejects_incomplete_or_unsupported_order_details(self) -> None:
        original = purchase_body()
        invalid = [
            (original.replace("合計: ￥50", "合計: ￥51"), "商品価格の合計"),
            (original.replace("消費税 ￥5", "消費税 ￥51"), "内税額"),
            (original.replace("（消費税 ￥5 込み）", ""), "項目が不足"),
            (original.replace("Visa-0000", "PayPal"), "設定にない支払方法"),
            (original.replace("JST", "PST"), "注文日時"),
            (original.replace("2026/11/13", "2026/02/30"), "注文日時"),
            (original.replace(ORDER, "not-an-order"), "注文番号"),
            (original.replace("￥50", "$50"), "JPY"),
            (original.replace(f"{ITEM} ￥50", f"{ITEM} ￥50\n価格のない商品"), "商品名・JPY価格"),
            (original.replace("￥50", "￥1,00"), "JPY"),
            (original + "\n合計: ￥50", "重複"),
            (original.replace("Visa-0000", "Visa-0000\n別の支払方法 ￥10"), "設定にない支払方法"),
        ]
        for body, error in invalid:
            with self.subTest(error=error, body=body):
                with self.assertRaisesRegex(GooglePlayTxnError, error):
                    parse_purchase_text(body, Path("invalid.eml"), self.settings)

    def test_unknown_seller_and_custom_settings(self) -> None:
        body = purchase_body().replace("Sample Comics A Inc.", "別の購入元")
        purchase = parse_purchase_text(body, Path("purchase.eml"), self.settings)
        rendered = render_transactions([purchase], self.settings)
        self.assertIn("'Google Play", rendered)
        self.assertIn("費用:その他:使途不明金  50 JPY", rendered)

        config = json.loads(Path("config/googleplay_email_to_txn.json").read_text(encoding="utf-8"))
        config["payment_accounts"] = {"Visa-0000": "負債:カード"}
        config["seller_rules"]["別の購入元"] = {"transaction_name": "書籍店", "expense_account": "費用:本"}
        path = self.root / "custom.json"
        path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        settings = load_settings(path)
        rendered = render_transactions([purchase], settings)
        self.assertIn("'書籍店", rendered)
        self.assertIn("費用:本  50 JPY", rendered)
        self.assertIn("負債:カード  -50 JPY", rendered)

    def test_zero_tax_and_free_items(self) -> None:
        body = purchase_body().replace("￥50", "￥0").replace("消費税 ￥5", "消費税 ￥0")
        purchase = parse_purchase_text(body, Path("free.eml"), self.settings)
        rendered = render_transactions([purchase], self.settings)
        self.assertIn("費用:電子書籍  0 JPY", rendered)
        self.assertNotIn("費用:税金", rendered)

    def test_line_and_nico_have_manga_and_payment_postings_without_tax(self) -> None:
        patterns = (
            ("Sample Comics B Inc.", "サンプル漫画B", "500マンガコイン (サンプル漫画B)", 500),
            ("Sample Comics C Inc.", "サンプル漫画C", "360 サンプル漫画Cコイン (サンプル漫画C - サンプルアプリ)", 360),
        )
        for seller, name, title, amount in patterns:
            with self.subTest(name=name):
                plain = purchase_body().replace("Sample Comics A Inc.", seller).replace(ITEM, title)
                plain = plain.replace("￥50", f"￥{amount}").replace("消費税 ￥5", "消費税 ￥0")
                html = html_body().replace("Sample Comics A Inc.", seller).replace(ITEM, title)
                html = html.replace("￥50", f"￥{amount}").replace("消費税 ￥5", "消費税 ￥0")
                plain_path = self._write_eml("plain.eml", plain)
                html_path = self._write_eml("html.eml", html, html=True)
                result = read_purchases([plain_path, html_path], self.settings)
                self.assertEqual(1, result.duplicate_messages)
                self.assertEqual(0, result.purchases[0].tax)
                self.assertEqual(
                    f"2026-11-13  '{name}\n"
                    f"    ; Google Play 注文番号: {ORDER} / {seller}\n"
                    f"    費用:電子書籍  {amount} JPY  ; {title}\n"
                    f"    資産:決済口座  -{amount} JPY\n",
                    render_transactions(result.purchases, self.settings),
                )

    def test_mixed_apps_keep_tax_only_on_piccoma(self) -> None:
        line = purchase_body().replace("Sample Comics A Inc.", "Sample Comics B Inc.")
        line = line.replace(ITEM, "500マンガコイン (サンプル漫画B)")
        line = line.replace("￥50", "￥500").replace("消費税 ￥5", "消費税 ￥0")
        line = line.replace(ORDER, "GPA.1111-2222-3333-55555")
        nico = purchase_body().replace("Sample Comics A Inc.", "Sample Comics C Inc.")
        nico = nico.replace(ITEM, "360 サンプル漫画Cコイン (サンプル漫画C - サンプルアプリ)")
        nico = nico.replace("￥50", "￥360").replace("消費税 ￥5", "消費税 ￥0")
        nico = nico.replace(ORDER, "GPA.1111-2222-3333-66666")
        for filename, body in (("piccoma.eml", purchase_body()), ("line.eml", line), ("nico.eml", nico)):
            self._write_eml(filename, body)
        result = read_purchases(find_eml_files([self.root]), self.settings)
        blocks = render_transactions(result.purchases, self.settings).strip().split("\n\n")
        self.assertEqual(3, len(blocks))
        self.assertIn("費用:税金:消費税:税率10％  5 JPY", blocks[0])
        self.assertIn("費用:その他:内税  -5 JPY", blocks[0])
        for block in blocks[1:]:
            self.assertNotIn("費用:税金", block)
            self.assertNotIn("費用:その他:内税", block)

    def test_flowed_plain_body_restores_japanese_and_word_breaks(self) -> None:
        body = purchase_body().replace("Sample Comics A Inc.", "Sample Comics B Inc.")
        body = body.replace(ITEM, "500マンガコイン (サンプル漫画B)")
        body = body.replace("￥50", "￥500").replace("消費税 ￥5", "消費税 ￥0")
        for delsp, wrapped in (
            ("yes", body.replace("完了しました。", "完了しまし \nた。").replace("Digital Frontier", "Digital Fron \ntier")),
            ("no", body.replace("Digital Frontier", "Digital \nFrontier")),
        ):
            with self.subTest(delsp=delsp):
                message = EmailMessage()
                message["From"] = "Google Play <googleplay-noreply@google.com>"
                message["Subject"] = "Google Play のご注文明細"
                message.set_content(wrapped, params={"format": "flowed", "delsp": delsp})
                path = self.root / "flowed.eml"
                path.write_bytes(message.as_bytes())
                result = read_purchases([path], self.settings)
                expected = parse_purchase_text(body, path, self.settings)
                self.assertEqual([expected], result.purchases)

    def test_rejects_invalid_configuration(self) -> None:
        defaults = json.loads(Path("config/googleplay_email_to_txn.json").read_text(encoding="utf-8"))
        for invalid in ([], {**defaults, "version": 2}, {**defaults, "payment_accounts": {}},
                        {**defaults, "seller_rules": []}, {**defaults, "tax_account": "bad\nposting"},
                        {**defaults, "seller_rules": {"seller": None}}):
            with self.subTest(invalid=invalid):
                path = self.root / "bad.json"
                path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaises(GooglePlayTxnError):
                    load_settings(path)
        path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(GooglePlayTxnError, "設定JSON"):
            load_settings(path)

    def test_input_errors(self) -> None:
        with self.assertRaisesRegex(GooglePlayTxnError, "入力が見つかりません"):
            find_eml_files([self.root / "missing"])
        path = self.root / "manifest.json"
        path.write_text("{}")
        with self.assertRaisesRegex(GooglePlayTxnError, "EMLファイル"):
            find_eml_files([path])

    def test_cli_writes_new_file_and_does_not_overwrite(self) -> None:
        self._write_eml("purchase.eml")
        output_dir = self.root / "output"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([str(self.root), "--output-dir", str(output_dir)])
        self.assertEqual(0, code)
        self.assertIn("SUMMARY transactions=1 items=1", stdout.getvalue())
        outputs = list(output_dir.glob("GooglePlay-*.txn"))
        self.assertEqual(1, len(outputs))
        original = outputs[0].read_text(encoding="utf-8")
        with self.assertRaisesRegex(GooglePlayTxnError, "既に存在"):
            write_new_file(outputs[0], "overwrite")
        self.assertEqual(original, outputs[0].read_text(encoding="utf-8"))
        self.assertEqual([outputs[0]], list(output_dir.iterdir()))

    def test_default_cli_paths(self) -> None:
        self._write_eml(".tmp/gmail-googleplay-export/nested/purchase.eml")
        # 作業ディレクトリはこのコンテキスト内だけ変更。設定パスはスクリプト基準で解決される。
        with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, main([]))
        self.assertEqual(1, len(list((self.root / ".tmp").glob("GooglePlay-*.txn"))))

    def test_cli_does_not_write_partial_results(self) -> None:
        self._write_eml("a-valid.eml")
        self._write_eml("z-invalid.eml", purchase_body().replace("Visa-0000", "unknown"))
        output_dir = self.root / "output"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, main([str(self.root), "--output-dir", str(output_dir)]))
        self.assertFalse(output_dir.exists())

    def test_cli_reports_no_purchases_without_output(self) -> None:
        self._write_eml("ad.eml", subject="キャンペーン")
        output_dir = self.root / "output"
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(2, main([str(self.root), "--output-dir", str(output_dir)]))
        self.assertIn("注文明細メールが見つかりません", stderr.getvalue())
        self.assertFalse(output_dir.exists())


if __name__ == "__main__":
    unittest.main()
