from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from bokiccio_poc.vision_receipt_to_txn import (
    CLOUD_PLATFORM_SCOPE,
    Receipt,
    ReceiptDiscount,
    ReceiptItem,
    ReceiptTax,
    ReceiptTxnError,
    PaymentAdjustment,
    _load_service_account_credentials,
    default_output_path,
    detect_document_text,
    extract_structured_receipt,
    genai_with_cache,
    load_settings,
    main,
    ocr_with_cache,
    parse_structured_receipt,
    render_transactions,
)


SAMPLE_OCR = """サンプルマーケット
サンプル店
TEL00-0000-0000
領収証
登録番号 T0000000000000
レジ 0106 2026 / 8 / 7 (金) 12:12
取0000 責:000000000
会員番号: ********00000000
麦茶 128*
わかめと胡瓜の酢の物 199*
揚げ茄子とオクラお浸し 199*
ビオ トロピカルマンゴー 219*
(ボーナスポイント 30 P)
龍角散ののどすっきり飴 139*
小 計 ¥884
外税 8%対象額 ¥884
外税 8% ¥70
合 計 ¥ 9 5 4
電子決済A ¥954
お釣り ¥0
お買上商品数:5
"""

class FakeAnnotation:
    def __init__(self, text):
        self.text = text


class FakeError:
    def __init__(self, message=""):
        self.message = message


class FakeResponse:
    def __init__(self, text="", error=""):
        self.full_text_annotation = FakeAnnotation(text)
        self.error = FakeError(error)


class FakeClient:
    def __init__(self, response):
        self.response = response

    def document_text_detection(self, *, image):
        return self.response


class FakeVision:
    class Image:
        def __init__(self, *, content):
            self.content = content


class FakeGenAIResponse:
    def __init__(self, text):
        self.text = text


class FakeGenAIModels:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


class FakeGenAIClient:
    def __init__(self, response):
        self.models = FakeGenAIModels(response)


class FakeGenAITypes:
    class Part:
        @staticmethod
        def from_bytes(*, data, mime_type):
            return {"data": data, "mime_type": mime_type}


class FakeServiceAccount:
    class Credentials:
        calls = []

        @classmethod
        def from_service_account_file(cls, path, **kwargs):
            cls.calls.append((path, kwargs))
            return "scoped-credentials"


class VisionReceiptToTxnTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = load_settings()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_service_account_credentials_use_cloud_platform_scope(self):
        FakeServiceAccount.Credentials.calls.clear()
        path = self.root / "credentials.json"

        credentials = _load_service_account_credentials(path, FakeServiceAccount)

        self.assertEqual("scoped-credentials", credentials)
        self.assertEqual(
            [(path, {"scopes": (CLOUD_PLATFORM_SCOPE,)})],
            FakeServiceAccount.Credentials.calls,
        )

    def test_default_payment_rules_map_labels_to_accounts(self):
        expected = "資産:決済口座"

        for label in ("デビット決済", "デビット決済（タッチ）", "デビット決済（電子）"):
            with self.subTest(label=label):
                self.assertEqual(expected, self.settings.credit_account(label))

        self.assertEqual(
            "資産:電子マネー:決済A",
            self.settings.credit_account("電子決済A"),
        )
        self.assertEqual("資産:現金", self.settings.credit_account("未対応の支払方法"))

    def test_renders_associated_and_independent_discounts(self):
        receipt = Receipt(
            source=self.root / "discount.jpg",
            merchant="店舗A",
            purchased_at=datetime(2026, 1, 3, 16, 6),
            items=(
                ReceiptItem(
                    name="商品A",
                    amount=218,
                    expense_account="費用:食費:食材費",
                    discounts=(ReceiptDiscount(label="会員割引クーポン 5%", amount=-11),),
                ),
                ReceiptItem(name="商品B", amount=68, expense_account="費用:食費:飲み物"),
            ),
            independent_discounts=(ReceiptDiscount(label="値引き", amount=-4),),
            subtotal=271,
            taxes=(ReceiptTax(included=False, rate=8, amount=22),),
            total=293,
            payment_label="電子決済A",
            credit_account="資産:電子マネー:決済A",
        )

        rendered = render_transactions([receipt], self.settings)

        self.assertIn("費用:食費:食材費  207 JPY     ; 商品A / 割引: 会員割引クーポン 5% -11 JPY", rendered)
        self.assertIn("費用:食費:飲み物  68 JPY     ; 商品B", rendered)
        self.assertIn("費用:未設定  -4 JPY     ; 割引: 値引き", rendered)
        self.assertIn("費用:税金:消費税:税率8％  22 JPY", rendered)
        self.assertIn("資産:電子マネー:決済A  -293 JPY", rendered)

    def test_included_tax_adds_offset_without_changing_total(self):
        receipt = Receipt(
            source=self.root / "included.jpg",
            merchant="店舗A",
            purchased_at=datetime(2026, 8, 8, 10, 0),
            items=(
                ReceiptItem(
                    name="商品A",
                    amount=110,
                    expense_account="費用:食費:食材費",
                ),
            ),
            subtotal=110,
            taxes=(ReceiptTax(included=True, rate=10, amount=10),),
            total=110,
            payment_label=None,
            credit_account="資産:現金",
        )

        rendered = render_transactions([receipt], self.settings)

        self.assertIn("費用:税金:消費税:税率10％  10 JPY", rendered)
        self.assertIn("費用:その他:内税  -10 JPY", rendered)
        self.assertIn("資産:現金  -110 JPY", rendered)

    def test_normalizes_mislabeled_included_tax_when_total_adds_tax(self):
        for subtotal, tax_amount, total in ((840, 67, 907), (390, 39, 429)):
            with self.subTest(subtotal=subtotal, tax_amount=tax_amount, total=total):
                document = {
                    "merchant": "外税店舗",
                    "purchased_at": "2026-08-09T12:32:00+09:00",
                    "items": [{
                        "name": "商品A",
                        "gross_amount": subtotal,
                        "expense_account": "費用:雑貨:消耗品",
                        "discounts": [],
                    }],
                    "unassigned_discounts": [],
                    "subtotal": subtotal,
                    "taxes": [{"included": True, "rate": 10, "amount": tax_amount}],
                    "total": total,
                    "payment_adjustments": [],
                    "payment_label": "デビット決済",
                    "payment_amount": total,
                }

                receipt = parse_structured_receipt(
                    document, self.root / f"external-{total}.jpg", self.settings
                )
                rendered = render_transactions([receipt], self.settings)

                self.assertEqual((ReceiptTax(included=False, rate=10, amount=tax_amount),), receipt.taxes)
                self.assertEqual((), receipt.warnings)
                self.assertNotIn("費用:その他:内税", rendered)
                self.assertIn(
                    f"資産:決済口座  -{total} JPY",
                    rendered,
                )

    def test_keeps_included_tax_when_subtotal_equals_total(self):
        document = {
            "merchant": "内税店舗",
            "purchased_at": "2026-08-09T09:56:00+09:00",
            "items": [{
                "name": "アイスコーヒー",
                "gross_amount": 350,
                "expense_account": "費用:食費:飲み物",
                "discounts": [],
            }],
            "unassigned_discounts": [],
            "subtotal": 350,
            "taxes": [{"included": True, "rate": 10, "amount": 31}],
            "total": 350,
            "payment_adjustments": [],
            "payment_label": "デビット決済",
            "payment_amount": 350,
        }

        receipt = parse_structured_receipt(
            document, self.root / "included-350.jpg", self.settings
        )
        rendered = render_transactions([receipt], self.settings)

        self.assertEqual((ReceiptTax(included=True, rate=10, amount=31),), receipt.taxes)
        self.assertEqual((), receipt.warnings)
        self.assertIn("費用:その他:内税  -31 JPY", rendered)
        self.assertIn("資産:決済口座  -350 JPY", rendered)

    def test_renders_local_and_gcs_source_metadata_after_header(self):
        def receipt(source):
            return Receipt(
                source=source,
                merchant="店舗A",
                purchased_at=datetime(2026, 1, 3, 16, 6),
                items=(ReceiptItem(name="商品A", amount=100, expense_account="費用:未設定"),),
                subtotal=100,
                taxes=(),
                total=100,
                payment_label=None,
                credit_account="資産:現金",
            )

        local_source = Path.cwd() / ".tmp/src-receipt/IMG_20260103_160802.jpg"
        local_lines = render_transactions([receipt(local_source)], self.settings).splitlines()
        gcs_lines = render_transactions(
            [receipt("gs://receipt-bucket/2026/IMG_20260103_160802.jpg")], self.settings
        ).splitlines()

        self.assertEqual(
            "    ; source: .tmp/src-receipt/IMG_20260103_160802.jpg",
            local_lines[1],
        )
        self.assertEqual(
            "    ; source: gs://receipt-bucket/2026/IMG_20260103_160802.jpg",
            gcs_lines[1],
        )
        self.assertEqual("    資産:現金  -100 JPY", local_lines[-1])
        self.assertEqual("    資産:現金  -100 JPY", gcs_lines[-1])
        with self.assertRaisesRegex(ReceiptTxnError, "source参照に改行"):
            render_transactions([receipt("gs://receipt-bucket/bad\nname.jpg")], self.settings)

    def test_parses_structured_receipt_and_validates_discounts(self):
        document = {
            "merchant": "店舗A",
            "purchased_at": "2026-01-03T16:06:00",
            "items": [
                {
                    "name": "商品A",
                    "gross_amount": 218,
                    "expense_account": "費用:食費:食材費",
                    "discounts": [{"label": "5%割引", "amount": -11}],
                },
                {
                    "name": "商品B",
                    "gross_amount": 68,
                    "expense_account": "費用:食費:飲み物",
                    "discounts": [],
                },
            ],
            "unassigned_discounts": [{"label": "値引き", "amount": -4}],
            "subtotal": 271,
            "taxes": [{"included": False, "rate": 8, "amount": 22}],
            "total": 293,
            "payment_adjustments": [],
            "payment_label": "電子決済A",
            "payment_amount": 293,
        }

        receipt = parse_structured_receipt(document, self.root / "structured.jpg", self.settings)

        self.assertEqual(207, receipt.items[0].net_amount)
        self.assertEqual("費用:食費:食材費", receipt.items[0].expense_account)
        self.assertEqual(-4, receipt.independent_discounts[0].amount)
        self.assertEqual("資産:電子マネー:決済A", receipt.credit_account)

        invalid_cases = {
            "positive_discount": {**document, "items": [
                {
                    "name": "商品A",
                    "gross_amount": 218,
                    "expense_account": "費用:食費:食材費",
                    "discounts": [{"label": "割引", "amount": 11}],
                }
            ]},
            "unknown_expense_account": {**document, "items": [
                {
                    "name": "商品A",
                    "gross_amount": 218,
                    "expense_account": "費用:存在しない科目",
                    "discounts": [{"label": "割引", "amount": -11}],
                }
            ]},
            "positive_payment_adjustment": {
                **document,
                "payment_adjustments": [{"label": "ポイント充当", "amount": 352}],
            },
            "missing": {key: value for key, value in document.items() if key != "merchant"},
        }
        for name, invalid in invalid_cases.items():
            with self.subTest(name=name), self.assertRaises(ReceiptTxnError):
                parse_structured_receipt(invalid, self.root / f"{name}.jpg", self.settings)

        warned = parse_structured_receipt(
            {**document, "subtotal": 272, "payment_amount": 292},
            self.root / "warned.jpg",
            self.settings,
        )
        self.assertEqual(3, len(warned.warnings))
        warned_txn = render_transactions([warned], self.settings)
        self.assertEqual(1, warned_txn.count("WARN:"))
        self.assertIn("商品・割引合計", warned_txn)
        self.assertIn("小計・外税合計", warned_txn)
        self.assertIn("支払金額", warned_txn)
        self.assertIn("資産:電子マネー:決済A  -293 JPY", warned_txn)

    def test_parses_point_redemption_after_total(self):
        document = {
            "merchant": "サンプルストアA",
            "purchased_at": "2026-01-15T19:54:00+09:00",
            "items": [
                {
                    "name": "商品A",
                    "gross_amount": 248,
                    "expense_account": "費用:食費:食材費",
                    "discounts": [],
                },
                {
                    "name": "商品B",
                    "gross_amount": 148,
                    "expense_account": "費用:食費:飲み物",
                    "discounts": [],
                },
                {
                    "name": "商品C",
                    "gross_amount": 108,
                    "expense_account": "費用:食費:間食費",
                    "discounts": [],
                },
            ],
            "unassigned_discounts": [],
            "subtotal": 504,
            "taxes": [{"included": False, "rate": 8, "amount": 40}],
            "total": 544,
            "payment_adjustments": [{"label": "ポイント充当", "amount": -352}],
            "payment_label": "電子決済A",
            "payment_amount": 192,
        }

        receipt = parse_structured_receipt(
            document,
            Path(".tmp/src-receipt.old/IMG_20260116_132852.jpg"),
            self.settings,
        )
        rendered = render_transactions([receipt], self.settings)

        self.assertEqual((), receipt.warnings)
        self.assertEqual(
            (PaymentAdjustment(label="ポイント充当", amount=-352),),
            receipt.payment_adjustments,
        )
        self.assertIn("費用:その他:ポイント割引  -352 JPY     ; 支払調整: ポイント充当", rendered)
        self.assertIn("資産:電子マネー:決済A  -192 JPY", rendered)
        self.assertNotIn("WARN:", rendered)

    def test_parses_fourteen_items_and_discounts_from_acceptance_receipt(self):
        item_values = [
            ("商品01", 218, -11),
            ("商品02", 68, -4),
            ("商品03", 298, -15),
            ("商品04", 348, -18),
            ("商品05", 128, -7),
            ("商品06", 88, -5),
            ("商品07", 168, -9),
            ("商品08", 398, -20),
            ("商品09", 338, -17),
            ("商品10", 158, -8),
            ("商品11", 128, -7),
            ("商品12", 238, -12),
            ("商品13", 100, -5),
            ("商品14", 328, -17),
        ]
        document = {
            "merchant": "サンプルマーケットB",
            "purchased_at": "2026-01-03T16:06:00",
            "items": [
                {
                    "name": name,
                    "gross_amount": amount,
                    "expense_account": "費用:食費:食材費",
                    "discounts": [{"label": "PSi 会員割引クーポン", "amount": discount}],
                }
                for name, amount, discount in item_values
            ],
            "unassigned_discounts": [],
            "subtotal": 2849,
            "taxes": [{"included": False, "rate": 8, "amount": 227}],
            "total": 3076,
            "payment_adjustments": [],
            "payment_label": "電子決済A",
            "payment_amount": 3076,
        }

        receipt = parse_structured_receipt(
            document,
            Path(".tmp/src-receipt/IMG_20260103_160802.jpg"),
            self.settings,
        )
        rendered = render_transactions([receipt], self.settings)

        self.assertEqual(14, len(receipt.items))
        self.assertEqual(3004, sum(item.amount for item in receipt.items))
        self.assertEqual(-155, sum(discount.amount for item in receipt.items for discount in item.discounts))
        self.assertEqual(2849, sum(item.net_amount for item in receipt.items))
        self.assertEqual(14, rendered.count("/ 割引:"))
        self.assertIn("費用:食費:食材費  64 JPY     ; 商品02", rendered)
        self.assertIn("費用:食費:食材費  311 JPY     ; 商品14", rendered)

    def test_extracts_structured_receipt_with_image_ocr_and_schema(self):
        image = self.root / "receipt.jpg"
        image.write_bytes(b"image")
        document = {"merchant": "店舗A"}
        client = FakeGenAIClient(FakeGenAIResponse(json.dumps(document)))

        actual = extract_structured_receipt(
            image, "OCR text", client, FakeGenAITypes, "gemini-test", self.settings
        )

        self.assertEqual(document, actual)
        call = client.models.calls[0]
        self.assertEqual("gemini-test", call["model"])
        self.assertEqual("image/jpeg", call["contents"][0]["mime_type"])
        self.assertIn("OCR text", call["contents"][1])
        self.assertIn("費用:食費:食材費", call["contents"][1])
        self.assertEqual("application/json", call["config"]["response_mime_type"])
        item_schema = call["config"]["response_json_schema"]["properties"]["items"]["items"]
        self.assertEqual(
            list(self.settings.expense_accounts),
            item_schema["properties"]["expense_account"]["enum"],
        )

    def test_genai_cache_includes_model_and_versions(self):
        image = self.root / "receipt.jpg"
        image.write_bytes(b"image")
        calls = []

        def extractor(path, ocr_text):
            calls.append((path, ocr_text))
            return {"merchant": "店舗A"}

        first, first_cached = genai_with_cache(
            image, "ocr", self.root / "genai-cache", extractor,
            model="gemini-a", expense_account_digest="accounts-a", use_cache=True,
        )
        second, second_cached = genai_with_cache(
            image, "ocr", self.root / "genai-cache", extractor,
            model="gemini-a", expense_account_digest="accounts-a", use_cache=True,
        )
        third, third_cached = genai_with_cache(
            image, "ocr", self.root / "genai-cache", extractor,
            model="gemini-b", expense_account_digest="accounts-a", use_cache=True,
        )
        fourth, fourth_cached = genai_with_cache(
            image, "ocr", self.root / "genai-cache", extractor,
            model="gemini-a", expense_account_digest="accounts-b", use_cache=True,
        )

        self.assertEqual(first, second)
        self.assertEqual(first, third)
        self.assertEqual(first, fourth)
        self.assertFalse(first_cached)
        self.assertTrue(second_cached)
        self.assertFalse(third_cached)
        self.assertFalse(fourth_cached)
        self.assertEqual(3, len(calls))

    def test_ocr_cache_avoids_second_detector_call(self):
        image = self.root / "receipt.jpg"
        image.write_bytes(b"image bytes")
        calls = []

        def detector(path):
            calls.append(path)
            return SAMPLE_OCR

        first, first_cached = ocr_with_cache(image, self.root / "cache", detector, use_cache=True)
        second, second_cached = ocr_with_cache(image, self.root / "cache", detector, use_cache=True)
        self.assertEqual(SAMPLE_OCR, first)
        self.assertEqual(first.rstrip(), second.rstrip())
        self.assertFalse(first_cached)
        self.assertTrue(second_cached)
        self.assertEqual(1, len(calls))

    def test_detect_document_text_reports_api_and_empty_errors(self):
        image = self.root / "receipt.jpg"
        image.write_bytes(b"image")
        with self.assertRaisesRegex(ReceiptTxnError, "OCRエラー"):
            detect_document_text(image, FakeClient(FakeResponse(error="quota")), FakeVision)
        with self.assertRaisesRegex(ReceiptTxnError, "返しません"):
            detect_document_text(image, FakeClient(FakeResponse()), FakeVision)
        self.assertEqual(
            SAMPLE_OCR,
            detect_document_text(image, FakeClient(FakeResponse(text=SAMPLE_OCR)), FakeVision),
        )

    def test_custom_payment_rule_and_output_name(self):
        config = self.root / "settings.json"
        config.write_text(
            json.dumps(
                {
                    "version": 1,
                    "expense_account": "費用:テスト",
                    "payment_adjustment_account": "費用:ポイントテスト",
                    "tax_accounts": {"8": "費用:税8", "10": "費用:税10"},
                    "included_tax_offset_account": "費用:内税",
                    "default_credit_account": "資産:現金テスト",
                    "payment_rules": [{"patterns": ["電子決済A"], "account": "資産:電子マネー:テスト"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        settings = load_settings(config)
        self.assertEqual("費用:ポイントテスト", settings.payment_adjustment_account)
        receipt = parse_structured_receipt(
            {
                "merchant": "店舗A",
                "purchased_at": "2026-08-07T12:12:00",
                "items": [{
                    "name": "商品A",
                    "gross_amount": 128,
                    "expense_account": "費用:テスト",
                    "discounts": [],
                }],
                "unassigned_discounts": [],
                "subtotal": 128,
                "taxes": [],
                "total": 128,
                "payment_adjustments": [],
                "payment_label": "電子決済A",
                "payment_amount": 128,
            },
            self.root / "custom.jpg",
            settings,
        )
        rendered = render_transactions([receipt], settings)
        self.assertIn("費用:テスト  128 JPY", rendered)
        self.assertIn("資産:電子マネー:テスト", rendered)
        self.assertEqual(
            Path(".tmp/Receipts-20260808-123456.txn"),
            default_output_path(datetime(2026, 8, 8, 12, 34, 56)),
        )

    def test_validates_expense_account_candidates(self):
        base = {
            "version": 1,
            "expense_account": "費用:未設定",
            "tax_accounts": {"8": "費用:税8"},
            "included_tax_offset_account": "費用:内税",
            "default_credit_account": "資産:現金",
            "payment_rules": [],
        }
        invalid_candidates = {
            "empty": [],
            "duplicate": [
                {"account": "費用:未設定", "description": "不明"},
                {"account": "費用:未設定", "description": "重複"},
            ],
            "missing_fallback": [
                {"account": "費用:食費:食材費", "description": "食材"},
            ],
        }
        for name, candidates in invalid_candidates.items():
            config = self.root / f"invalid-{name}.json"
            config.write_text(
                json.dumps(
                    {**base, "expense_account_candidates": candidates}, ensure_ascii=False
                ),
                encoding="utf-8",
            )
            with self.subTest(name=name), self.assertRaises(ReceiptTxnError):
                load_settings(config)

    def test_cli_uses_both_caches_without_google_packages(self):
        image = self.root / "receipt.jpg"
        image.write_bytes(b"hybrid receipt image")
        ocr_cache = self.root / "ocr-cache"
        genai_cache = self.root / "genai-cache"
        ocr_with_cache(image, ocr_cache, lambda _path: SAMPLE_OCR, use_cache=True)
        document = {
            "merchant": "店舗A",
            "purchased_at": "2026-01-03T16:06:00",
            "items": [{
                "name": "商品A",
                "gross_amount": 218,
                "expense_account": "費用:食費:食材費",
                "discounts": [{"label": "5%割引", "amount": -11}],
            }],
            "unassigned_discounts": [],
            "subtotal": 207,
            "taxes": [{"included": False, "rate": 8, "amount": 17}],
            "total": 224,
            "payment_adjustments": [],
            "payment_label": "電子決済A",
            "payment_amount": 224,
        }
        genai_with_cache(
            image, SAMPLE_OCR, genai_cache, lambda _path, _text: document,
            model="gemini-test",
            expense_account_digest=self.settings.expense_account_digest,
            use_cache=True,
        )
        output = self.root / "hybrid.txn"

        self.assertEqual(
            0,
            main([
                str(image),
                "--model", "gemini-test",
                "--ocr-cache", str(ocr_cache),
                "--genai-cache", str(genai_cache),
                "--output", str(output),
            ]),
        )

        rendered = output.read_text(encoding="utf-8")
        self.assertIn("費用:食費:食材費  207 JPY", rendered)
        self.assertIn("割引: 5%割引 -11 JPY", rendered)
        self.assertIn("資産:電子マネー:決済A", rendered)
        self.assertEqual(0o600, output.stat().st_mode & 0o777)

    def test_cli_keeps_incremental_output_when_later_receipt_fails(self):
        ocr_cache = self.root / "ocr-cache"
        genai_cache = self.root / "genai-cache"

        def document(day, account="費用:食費:食材費"):
            return {
                "merchant": f"店舗{day}",
                "purchased_at": f"2026-01-{day:02d}T10:00:00+09:00",
                "items": [{
                    "name": f"商品{day}",
                    "gross_amount": 100,
                    "expense_account": account,
                    "discounts": [],
                }],
                "unassigned_discounts": [],
                "subtotal": 100,
                "taxes": [],
                "total": 100,
                "payment_adjustments": [],
                "payment_label": None,
                "payment_amount": None,
            }

        images = []
        for day, account in (
            (1, "費用:食費:食材費"),
            (2, "費用:食費:飲み物"),
            (3, "費用:存在しない科目"),
        ):
            image = self.root / f"receipt-{day}.jpg"
            image.write_bytes(f"image-{day}".encode())
            images.append(image)
            ocr_with_cache(image, ocr_cache, lambda _path: SAMPLE_OCR, use_cache=True)
            genai_with_cache(
                image,
                SAMPLE_OCR,
                genai_cache,
                lambda _path, _text, value=document(day, account): value,
                model="gemini-test",
                expense_account_digest=self.settings.expense_account_digest,
                use_cache=True,
            )
        output = self.root / "partial.txn"

        result = main([
            *(str(image) for image in images),
            "--model", "gemini-test",
            "--ocr-cache", str(ocr_cache),
            "--genai-cache", str(genai_cache),
            "--output", str(output),
        ])

        self.assertEqual(2, result)
        rendered = output.read_text(encoding="utf-8")
        self.assertIn("店舗1", rendered)
        self.assertIn("店舗2", rendered)
        self.assertNotIn("店舗3", rendered)
        self.assertEqual(2, rendered.count("; source:"))

    def test_cli_does_not_write_output_when_first_receipt_fails(self):
        image = self.root / "receipt.jpg"
        image.write_bytes(b"invalid-first")
        ocr_cache = self.root / "ocr-cache"
        genai_cache = self.root / "genai-cache"
        ocr_with_cache(image, ocr_cache, lambda _path: SAMPLE_OCR, use_cache=True)
        invalid_document = {
            "merchant": "店舗A",
            "purchased_at": "2026-01-01T10:00:00+09:00",
            "items": [],
            "unassigned_discounts": [],
            "subtotal": 0,
            "taxes": [],
            "total": 0,
            "payment_adjustments": [],
            "payment_label": None,
            "payment_amount": None,
        }
        genai_with_cache(
            image,
            SAMPLE_OCR,
            genai_cache,
            lambda _path, _text: invalid_document,
            model="gemini-test",
            expense_account_digest=self.settings.expense_account_digest,
            use_cache=True,
        )
        new_output = self.root / "new.txn"

        new_result = main([
            str(image),
            "--model", "gemini-test",
            "--ocr-cache", str(ocr_cache),
            "--genai-cache", str(genai_cache),
            "--output", str(new_output),
        ])

        self.assertEqual(2, new_result)
        self.assertFalse(new_output.exists())

        existing_output = self.root / "existing.txn"
        existing_output.write_text("original\n", encoding="utf-8")

        result = main([
            str(image),
            "--model", "gemini-test",
            "--ocr-cache", str(ocr_cache),
            "--genai-cache", str(genai_cache),
            "--output", str(existing_output),
            "--overwrite",
        ])

        self.assertEqual(2, result)
        self.assertEqual("original\n", existing_output.read_text(encoding="utf-8"))

    def test_cli_rejects_existing_output_before_parsing(self):
        image = self.root / "receipt.jpg"
        image.write_bytes(b"uncached")
        output = self.root / "existing.txn"
        output.write_text("original\n", encoding="utf-8")

        result = main([str(image), "--output", str(output)])

        self.assertEqual(2, result)
        self.assertEqual("original\n", output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
