#!/usr/bin/env python3
"""Cloud Vision OCRとGeminiでレシートを読み、Tackler txn形式へ変換する。"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from .paths import config_path
from typing import Any, Callable, Iterable


DEFAULT_CONFIG_PATH = config_path("receipt_ocr.json")
SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".ico"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
DEFAULT_GENAI_MODEL = "gemini-3.5-flash-lite"
GENAI_PROMPT_VERSION = "3"
GENAI_SCHEMA_VERSION = "3"
GENAI_PROMPT = """日本語の小売レシートを正確に読み取り、指定された構造で返してください。
画像を主なレイアウト根拠とし、添付したCloud Vision OCR原文は文字と金額の補助根拠にしてください。
割引行が画像上で商品の直下にあり、その商品への割引と確認できる場合だけ、その商品のdiscountsに入れてください。
対応商品を確認できない割引はunassigned_discountsに入れてください。
合計表示後に適用されるポイント充当や支払時割引はpayment_adjustmentsに入れてください。
商品値引きや小計前の割引をpayment_adjustmentsへ重複して入れないでください。
割引額は負数、その他の金額は正の整数円としてください。推測で不足金額を補完しないでください。
各商品について、商品名と用途を優先して候補からexpense_accountを一つ選んでください。
店舗名だけを根拠に分類せず、十分に判断できない場合はfallback_expense_accountを選んでください。
費用科目を分類するために商品名、金額、割引を変更しないでください。

費用科目設定:
{expense_accounts}

Cloud Vision OCR原文:
{ocr_text}
"""
GENAI_RECEIPT_SCHEMA_TEMPLATE: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "merchant", "purchased_at", "items", "unassigned_discounts", "subtotal",
        "taxes", "total", "payment_adjustments", "payment_label", "payment_amount",
    ],
    "properties": {
        "merchant": {"type": "string"},
        "purchased_at": {"type": "string", "format": "date-time"},
        "items": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "gross_amount", "discounts", "expense_account"],
                "properties": {
                    "name": {"type": "string"},
                    "gross_amount": {"type": "integer", "minimum": 1},
                    "expense_account": {"type": "string"},
                    "discounts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["label", "amount"],
                            "properties": {
                                "label": {"type": "string"},
                                "amount": {"type": "integer", "maximum": -1},
                            },
                        },
                    },
                },
            },
        },
        "unassigned_discounts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "amount"],
                "properties": {
                    "label": {"type": "string"},
                    "amount": {"type": "integer", "maximum": -1},
                },
            },
        },
        "subtotal": {"type": "integer", "minimum": 0},
        "taxes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["included", "rate", "amount"],
                "properties": {
                    "included": {"type": "boolean"},
                    "rate": {"type": "integer", "minimum": 1, "maximum": 100},
                    "amount": {"type": "integer", "minimum": 0},
                },
            },
        },
        "total": {"type": "integer", "minimum": 0},
        "payment_adjustments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "amount"],
                "properties": {
                    "label": {"type": "string"},
                    "amount": {"type": "integer", "maximum": -1},
                },
            },
        },
        "payment_label": {"type": ["string", "null"]},
        "payment_amount": {"type": ["integer", "null"], "minimum": 0},
    },
}


class ReceiptTxnError(RuntimeError):
    """OCR、レシート解析、設定、または保存を安全に継続できない場合のエラー。"""


@dataclass(frozen=True)
class PaymentRule:
    patterns: tuple[str, ...]
    account: str


@dataclass(frozen=True)
class ExpenseAccountCandidate:
    account: str
    description: str


@dataclass(frozen=True)
class ReceiptSettings:
    expense_account: str
    expense_account_candidates: tuple[ExpenseAccountCandidate, ...]
    payment_adjustment_account: str
    tax_accounts: dict[int, str]
    included_tax_offset_account: str
    default_credit_account: str
    payment_rules: tuple[PaymentRule, ...]

    @property
    def expense_accounts(self) -> tuple[str, ...]:
        return tuple(candidate.account for candidate in self.expense_account_candidates)

    @property
    def expense_account_digest(self) -> str:
        payload = {
            "fallback_expense_account": self.expense_account,
            "expense_account_candidates": [
                {"account": candidate.account, "description": candidate.description}
                for candidate in self.expense_account_candidates
            ],
        }
        return hashlib.sha256(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()

    def credit_account(self, payment_label: str | None) -> str:
        searchable = _searchable(payment_label or "")
        for rule in self.payment_rules:
            if any(pattern in searchable for pattern in rule.patterns):
                return rule.account
        return self.default_credit_account


@dataclass(frozen=True)
class ReceiptDiscount:
    label: str
    amount: int


@dataclass(frozen=True)
class PaymentAdjustment:
    label: str
    amount: int


@dataclass(frozen=True)
class ReceiptItem:
    name: str
    amount: int
    expense_account: str
    discounts: tuple[ReceiptDiscount, ...] = ()

    @property
    def net_amount(self) -> int:
        return self.amount + sum(discount.amount for discount in self.discounts)


@dataclass(frozen=True)
class ReceiptTax:
    included: bool
    rate: int
    amount: int


@dataclass(frozen=True)
class Receipt:
    source: Path | str
    merchant: str
    purchased_at: datetime
    items: tuple[ReceiptItem, ...]
    subtotal: int
    taxes: tuple[ReceiptTax, ...]
    total: int
    payment_label: str | None
    credit_account: str
    independent_discounts: tuple[ReceiptDiscount, ...] = ()
    payment_amount: int | None = None
    payment_adjustments: tuple[PaymentAdjustment, ...] = ()
    warnings: tuple[str, ...] = ()


def _nonempty_string(value: object, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReceiptTxnError(f"{location} は空でない文字列で指定してください")
    normalized = value.strip()
    if "\r" in normalized or "\n" in normalized:
        raise ReceiptTxnError(f"{location} に改行は指定できません")
    return normalized


def _searchable(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).upper()
    return re.sub(r"[^0-9A-Z一-龠ぁ-んァ-ヶ]+", "", normalized)


def load_settings(path: str | Path = DEFAULT_CONFIG_PATH) -> ReceiptSettings:
    config_path = Path(path)
    try:
        document = json.loads(config_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise ReceiptTxnError(f"設定はUTF-8で保存してください: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise ReceiptTxnError(
            f"設定JSONが不正です: {config_path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(document, dict) or document.get("version") != 1:
        raise ReceiptTxnError(f"設定JSONはversion 1のオブジェクトで指定してください: {config_path}")

    expense_account = _nonempty_string(document.get("expense_account"), "expense_account")
    candidates_value = document.get("expense_account_candidates")
    if candidates_value is None:
        expense_account_candidates = (
            ExpenseAccountCandidate(
                account=expense_account,
                description="他の費用科目を判断できない場合",
            ),
        )
    else:
        if not isinstance(candidates_value, list) or not candidates_value:
            raise ReceiptTxnError("expense_account_candidatesは空でない配列で指定してください")
        candidates: list[ExpenseAccountCandidate] = []
        seen_accounts: set[str] = set()
        for index, value in enumerate(candidates_value):
            if not isinstance(value, dict):
                raise ReceiptTxnError(
                    f"expense_account_candidates[{index}]はオブジェクトで指定してください"
                )
            if set(value) != {"account", "description"}:
                raise ReceiptTxnError(
                    f"expense_account_candidates[{index}]はaccountとdescriptionを指定してください"
                )
            account = _nonempty_string(
                value["account"], f"expense_account_candidates[{index}].account"
            )
            description = _nonempty_string(
                value["description"], f"expense_account_candidates[{index}].description"
            )
            if account in seen_accounts:
                raise ReceiptTxnError(f"expense_account_candidatesのaccountが重複しています: {account}")
            seen_accounts.add(account)
            candidates.append(ExpenseAccountCandidate(account, description))
        if expense_account not in seen_accounts:
            raise ReceiptTxnError(
                "expense_account_candidatesにはexpense_accountのフォールバック科目を含めてください"
            )
        expense_account_candidates = tuple(candidates)

    tax_value = document.get("tax_accounts")
    if not isinstance(tax_value, dict) or not tax_value:
        raise ReceiptTxnError("tax_accountsは税率をキーとする空でないオブジェクトで指定してください")
    tax_accounts: dict[int, str] = {}
    for raw_rate, raw_account in tax_value.items():
        try:
            rate = int(raw_rate)
        except (TypeError, ValueError) as exc:
            raise ReceiptTxnError(f"tax_accountsの税率が不正です: {raw_rate!r}") from exc
        if rate <= 0 or rate > 100:
            raise ReceiptTxnError(f"tax_accountsの税率は1〜100で指定してください: {rate}")
        tax_accounts[rate] = _nonempty_string(raw_account, f"tax_accounts[{raw_rate!r}]")

    rules_value = document.get("payment_rules", [])
    if not isinstance(rules_value, list):
        raise ReceiptTxnError("payment_rulesは配列で指定してください")
    rules: list[PaymentRule] = []
    for index, value in enumerate(rules_value):
        if not isinstance(value, dict):
            raise ReceiptTxnError(f"payment_rules[{index}]はオブジェクトで指定してください")
        patterns_value = value.get("patterns")
        if not isinstance(patterns_value, list) or not patterns_value:
            raise ReceiptTxnError(f"payment_rules[{index}].patternsは空でない配列で指定してください")
        patterns = tuple(
            _searchable(_nonempty_string(pattern, f"payment_rules[{index}].patterns"))
            for pattern in patterns_value
        )
        if any(not pattern for pattern in patterns):
            raise ReceiptTxnError(f"payment_rules[{index}].patternsは記号だけでは指定できません")
        rules.append(
            PaymentRule(
                patterns=patterns,
                account=_nonempty_string(value.get("account"), f"payment_rules[{index}].account"),
            )
        )

    return ReceiptSettings(
        expense_account=expense_account,
        expense_account_candidates=expense_account_candidates,
        payment_adjustment_account=_nonempty_string(
            document.get("payment_adjustment_account", "費用:その他:ポイント割引"),
            "payment_adjustment_account",
        ),
        tax_accounts=tax_accounts,
        included_tax_offset_account=_nonempty_string(
            document.get("included_tax_offset_account"), "included_tax_offset_account"
        ),
        default_credit_account=_nonempty_string(
            document.get("default_credit_account"), "default_credit_account"
        ),
        payment_rules=tuple(rules),
    )


def find_images(inputs: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for input_path in inputs:
        if not input_path.exists():
            raise ReceiptTxnError(f"入力が見つかりません: {input_path}")
        if input_path.is_file():
            if input_path.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
                raise ReceiptTxnError(f"対応していない画像形式です: {input_path}")
            found.append(input_path)
        elif input_path.is_dir():
            found.extend(
                path
                for path in input_path.rglob("*")
                if path.is_file() and path.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES
            )
        else:
            raise ReceiptTxnError(f"通常ファイルまたはディレクトリではありません: {input_path}")
    images = sorted(set(path.resolve() for path in found))
    if not images:
        raise ReceiptTxnError("対象となるレシート画像が見つかりません")
    for image in images:
        if image.stat().st_size > MAX_IMAGE_BYTES:
            raise ReceiptTxnError(f"画像がVision APIの20MB上限を超えています: {image}")
    return images


def _load_service_account_credentials(path: Path, service_account_module: Any) -> Any:
    return service_account_module.Credentials.from_service_account_file(
        path,
        scopes=(CLOUD_PLATFORM_SCOPE,),
    )


def build_vision_client(credentials_path: Path | None) -> tuple[Any, Any]:
    try:
        from google.cloud import vision
    except ImportError as exc:
        raise ReceiptTxnError(
            "Cloud Vision依存がありません。"
            "`uv sync` を実行してください"
        ) from exc
    credentials = None
    if credentials_path is not None:
        try:
            from google.oauth2 import service_account
        except ImportError as exc:
            raise ReceiptTxnError("Google認証依存がありません") from exc
        credentials = _load_service_account_credentials(credentials_path, service_account)
    return vision.ImageAnnotatorClient(credentials=credentials), vision


def build_genai_client(
    project: str,
    location: str,
    credentials_path: Path | None,
) -> tuple[Any, Any]:
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise ReceiptTxnError(
            "Google Gen AI SDK依存がありません。"
            "`uv sync` を実行してください"
        ) from exc
    credentials = None
    if credentials_path is not None:
        try:
            from google.oauth2 import service_account
        except ImportError as exc:
            raise ReceiptTxnError("Google認証依存がありません") from exc
        credentials = _load_service_account_credentials(credentials_path, service_account)
    client = genai.Client(
        vertexai=True,
        project=project,
        location=location,
        credentials=credentials,
        http_options=types.HttpOptions(api_version="v1"),
    )
    return client, types


def detect_document_text(path: Path, client: Any, vision_module: Any) -> str:
    content = path.read_bytes()
    image = vision_module.Image(content=content)
    response = client.document_text_detection(image=image)
    error = getattr(getattr(response, "error", None), "message", "")
    if error:
        raise ReceiptTxnError(f"Vision API OCRエラー: {path}: {error}")
    annotation = getattr(response, "full_text_annotation", None)
    text = getattr(annotation, "text", "") if annotation is not None else ""
    if not isinstance(text, str) or not text.strip():
        raise ReceiptTxnError(f"Vision APIがOCRテキストを返しませんでした: {path}")
    return text


def _genai_prompt(settings: ReceiptSettings, ocr_text: str) -> str:
    expense_accounts = {
        "fallback_expense_account": settings.expense_account,
        "candidates": [
            {"account": candidate.account, "description": candidate.description}
            for candidate in settings.expense_account_candidates
        ],
    }
    return GENAI_PROMPT.format(
        expense_accounts=json.dumps(expense_accounts, ensure_ascii=False, indent=2),
        ocr_text=ocr_text,
    )


def _genai_receipt_schema(settings: ReceiptSettings) -> dict[str, Any]:
    schema = json.loads(json.dumps(GENAI_RECEIPT_SCHEMA_TEMPLATE))
    item_properties = schema["properties"]["items"]["items"]["properties"]
    item_properties["expense_account"]["enum"] = list(settings.expense_accounts)
    return schema


def extract_structured_receipt(
    path: Path,
    ocr_text: str,
    client: Any,
    types_module: Any,
    model: str,
    settings: ReceiptSettings,
) -> dict[str, Any]:
    mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    image_part = types_module.Part.from_bytes(data=path.read_bytes(), mime_type=mime_type)
    response = client.models.generate_content(
        model=model,
        contents=[image_part, _genai_prompt(settings, ocr_text)],
        config={
            "response_mime_type": "application/json",
            "response_json_schema": _genai_receipt_schema(settings),
        },
    )
    response_text = getattr(response, "text", None)
    if not isinstance(response_text, str) or not response_text.strip():
        raise ReceiptTxnError(f"Geminiが構造化応答を返しませんでした: {path}")
    try:
        document = json.loads(response_text)
    except json.JSONDecodeError as exc:
        raise ReceiptTxnError(
            f"Gemini応答JSONが不正です: {path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(document, dict):
        raise ReceiptTxnError(f"Gemini応答はJSONオブジェクトである必要があります: {path}")
    return document


def _atomic_write(path: Path, data: bytes, *, overwrite: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
            temporary_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o600)
        temporary_path = Path(temporary_name)
        if overwrite:
            os.replace(temporary_path, path)
            temporary_name = None
        else:
            try:
                os.link(temporary_path, path)
            except FileExistsError as exc:
                raise ReceiptTxnError(f"出力ファイルが既に存在します: {path}") from exc
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _image_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ocr_with_cache(
    path: Path,
    cache_dir: Path,
    detector: Callable[[Path], str],
    *,
    use_cache: bool,
) -> tuple[str, bool]:
    cache_path = cache_dir / f"{_image_digest(path)}.txt"
    if use_cache and cache_path.exists():
        try:
            text = cache_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ReceiptTxnError(f"OCRキャッシュはUTF-8で保存してください: {cache_path}") from exc
        if not text.strip():
            raise ReceiptTxnError(f"OCRキャッシュが空です: {cache_path}")
        return text, True
    text = detector(path)
    if use_cache:
        _atomic_write(cache_path, (text.rstrip("\n") + "\n").encode("utf-8"), overwrite=True)
    return text, False


def _genai_cache_identity(
    path: Path, model: str, expense_account_digest: str
) -> dict[str, str]:
    return {
        "image_sha256": _image_digest(path),
        "model": model,
        "prompt_version": GENAI_PROMPT_VERSION,
        "schema_version": GENAI_SCHEMA_VERSION,
        "expense_account_digest": expense_account_digest,
    }


def genai_with_cache(
    path: Path,
    ocr_text: str,
    cache_dir: Path,
    extractor: Callable[[Path, str], dict[str, Any]],
    *,
    model: str,
    expense_account_digest: str,
    use_cache: bool,
) -> tuple[dict[str, Any], bool]:
    identity = _genai_cache_identity(path, model, expense_account_digest)
    identity_digest = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    cache_path = cache_dir / f"{identity_digest}.json"
    if use_cache and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except UnicodeDecodeError as exc:
            raise ReceiptTxnError(f"GeminiキャッシュはUTF-8で保存してください: {cache_path}") from exc
        except json.JSONDecodeError as exc:
            raise ReceiptTxnError(
                f"GeminiキャッシュJSONが不正です: {cache_path}:{exc.lineno}:{exc.colno}: {exc.msg}"
            ) from exc
        if not isinstance(cached, dict) or cached.get("identity") != identity:
            raise ReceiptTxnError(f"Geminiキャッシュの識別情報が一致しません: {cache_path}")
        document = cached.get("receipt")
        if not isinstance(document, dict):
            raise ReceiptTxnError(f"Geminiキャッシュにreceiptオブジェクトがありません: {cache_path}")
        return document, True
    document = extractor(path, ocr_text)
    if not isinstance(document, dict):
        raise ReceiptTxnError(f"Gemini抽出結果はJSONオブジェクトである必要があります: {path}")
    if use_cache:
        payload = json.dumps(
            {"identity": identity, "receipt": document},
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ).encode("utf-8") + b"\n"
        _atomic_write(cache_path, payload, overwrite=True)
    return document, False


def _normalize_tax_inclusion(
    taxes: tuple[ReceiptTax, ...], subtotal: int, total: int
) -> tuple[ReceiptTax, ...]:
    external_tax_total = sum(tax.amount for tax in taxes if not tax.included)
    all_tax_total = sum(tax.amount for tax in taxes)
    if subtotal + external_tax_total != total and subtotal + all_tax_total == total:
        return tuple(replace(tax, included=False) for tax in taxes)
    return taxes


def _validate_receipt(receipt: Receipt, settings: ReceiptSettings) -> tuple[str, ...]:
    if not receipt.items:
        raise ReceiptTxnError(f"商品明細がありません: {receipt.source}")
    for item in receipt.items:
        if item.amount <= 0:
            raise ReceiptTxnError(f"商品金額は正数で指定してください: {receipt.source}: {item.name!r}")
        if item.expense_account not in settings.expense_accounts:
            raise ReceiptTxnError(
                f"候補外の費用科目です: {receipt.source}: {item.expense_account!r}"
            )
        if item.net_amount < 0:
            raise ReceiptTxnError(f"割引後の商品金額が負数です: {receipt.source}: {item.name!r}")
        for discount in item.discounts:
            if discount.amount >= 0:
                raise ReceiptTxnError(f"割引額は負数で指定してください: {receipt.source}: {discount.label!r}")
    for discount in receipt.independent_discounts:
        if discount.amount >= 0:
            raise ReceiptTxnError(f"割引額は負数で指定してください: {receipt.source}: {discount.label!r}")
    for adjustment in receipt.payment_adjustments:
        if adjustment.amount >= 0:
            raise ReceiptTxnError(
                f"支払調整額は負数で指定してください: {receipt.source}: {adjustment.label!r}"
            )
    if receipt.payment_amount is not None and receipt.payment_amount < 0:
        raise ReceiptTxnError(f"支払金額は0以上で指定してください: {receipt.source}")
    if receipt.payment_label is None and receipt.payment_adjustments:
        raise ReceiptTxnError(f"支払方法なしでは支払調整を指定できません: {receipt.source}")
    for tax in receipt.taxes:
        if tax.amount < 0:
            raise ReceiptTxnError(f"税額は0以上で指定してください: {receipt.source}: {tax.amount}")
        if tax.rate not in settings.tax_accounts:
            raise ReceiptTxnError(f"税率{tax.rate}%の勘定設定がありません: {receipt.source}")

    warnings: list[str] = []
    posting_subtotal = (
        sum(item.net_amount for item in receipt.items)
        + sum(discount.amount for discount in receipt.independent_discounts)
    )
    if posting_subtotal != receipt.subtotal:
        warnings.append(
            f"商品・割引合計 {posting_subtotal} JPY が小計 {receipt.subtotal} JPY と一致しません"
        )
    external_tax_total = sum(tax.amount for tax in receipt.taxes if not tax.included)
    if receipt.subtotal + external_tax_total != receipt.total:
        warnings.append(
            f"小計・外税合計 {receipt.subtotal + external_tax_total} JPY が"
            f"合計 {receipt.total} JPY と一致しません"
        )
    if receipt.payment_amount is not None:
        adjusted_total = receipt.total + sum(
            adjustment.amount for adjustment in receipt.payment_adjustments
        )
        if adjusted_total != receipt.payment_amount:
            warnings.append(
                f"合計・支払調整後 {adjusted_total} JPY が"
                f"支払金額 {receipt.payment_amount} JPY と一致しません"
            )
    return tuple(warnings)


def _object_value(value: object, location: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReceiptTxnError(f"{location} はオブジェクトで指定してください")
    return value


def _array_value(value: object, location: str) -> list[Any]:
    if not isinstance(value, list):
        raise ReceiptTxnError(f"{location} は配列で指定してください")
    return value


def _integer_value(value: object, location: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReceiptTxnError(f"{location} は整数で指定してください")
    return value


def _boolean_value(value: object, location: str) -> bool:
    if not isinstance(value, bool):
        raise ReceiptTxnError(f"{location} は真偽値で指定してください")
    return value


def _required_keys(value: dict[str, Any], expected: set[str], location: str) -> None:
    missing = expected - value.keys()
    unexpected = value.keys() - expected
    if missing:
        raise ReceiptTxnError(f"{location} に必須項目がありません: {', '.join(sorted(missing))}")
    if unexpected:
        raise ReceiptTxnError(f"{location} に未対応項目があります: {', '.join(sorted(unexpected))}")


def _structured_discount(value: object, location: str) -> ReceiptDiscount:
    document = _object_value(value, location)
    _required_keys(document, {"label", "amount"}, location)
    discount = ReceiptDiscount(
        label=_nonempty_string(document["label"], f"{location}.label"),
        amount=_integer_value(document["amount"], f"{location}.amount"),
    )
    if discount.amount >= 0:
        raise ReceiptTxnError(f"{location}.amount は負数で指定してください")
    return discount


def _structured_payment_adjustment(value: object, location: str) -> PaymentAdjustment:
    document = _object_value(value, location)
    _required_keys(document, {"label", "amount"}, location)
    adjustment = PaymentAdjustment(
        label=_nonempty_string(document["label"], f"{location}.label"),
        amount=_integer_value(document["amount"], f"{location}.amount"),
    )
    if adjustment.amount >= 0:
        raise ReceiptTxnError(f"{location}.amount は負数で指定してください")
    return adjustment


def parse_structured_receipt(
    document: dict[str, Any],
    source: Path,
    settings: ReceiptSettings,
) -> Receipt:
    expected = {
        "merchant", "purchased_at", "items", "unassigned_discounts", "subtotal",
        "taxes", "total", "payment_adjustments", "payment_label", "payment_amount",
    }
    _required_keys(document, expected, "Gemini応答")
    purchased_at_text = _nonempty_string(document["purchased_at"], "purchased_at")
    try:
        purchased_at = datetime.fromisoformat(purchased_at_text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReceiptTxnError(f"purchased_at がISO 8601日時ではありません: {purchased_at_text!r}") from exc

    items: list[ReceiptItem] = []
    for index, raw_item in enumerate(_array_value(document["items"], "items")):
        location = f"{source}: items[{index}]"
        item_document = _object_value(raw_item, location)
        _required_keys(
            item_document,
            {"name", "gross_amount", "discounts", "expense_account"},
            location,
        )
        discounts = tuple(
            _structured_discount(value, f"{location}.discounts[{discount_index}]")
            for discount_index, value in enumerate(
                _array_value(item_document["discounts"], f"{location}.discounts")
            )
        )
        items.append(
            ReceiptItem(
                name=_nonempty_string(item_document["name"], f"{location}.name"),
                amount=_integer_value(item_document["gross_amount"], f"{location}.gross_amount"),
                expense_account=_nonempty_string(
                    item_document["expense_account"], f"{location}.expense_account"
                ),
                discounts=discounts,
            )
        )

    independent_discounts = tuple(
        _structured_discount(value, f"unassigned_discounts[{index}]")
        for index, value in enumerate(
            _array_value(document["unassigned_discounts"], "unassigned_discounts")
        )
    )
    taxes: list[ReceiptTax] = []
    for index, raw_tax in enumerate(_array_value(document["taxes"], "taxes")):
        location = f"taxes[{index}]"
        tax_document = _object_value(raw_tax, location)
        _required_keys(tax_document, {"included", "rate", "amount"}, location)
        taxes.append(
            ReceiptTax(
                included=_boolean_value(tax_document["included"], f"{location}.included"),
                rate=_integer_value(tax_document["rate"], f"{location}.rate"),
                amount=_integer_value(tax_document["amount"], f"{location}.amount"),
            )
        )

    payment_adjustments = tuple(
        _structured_payment_adjustment(value, f"payment_adjustments[{index}]")
        for index, value in enumerate(
            _array_value(document["payment_adjustments"], "payment_adjustments")
        )
    )
    payment_label_value = document["payment_label"]
    payment_amount_value = document["payment_amount"]
    if payment_label_value is None and payment_amount_value is None:
        payment_label = None
        payment_amount = None
    elif payment_label_value is None or payment_amount_value is None:
        raise ReceiptTxnError("payment_labelとpayment_amountは両方指定するか両方nullにしてください")
    else:
        payment_label = _nonempty_string(payment_label_value, "payment_label")
        payment_amount = _integer_value(payment_amount_value, "payment_amount")

    subtotal = _integer_value(document["subtotal"], "subtotal")
    total = _integer_value(document["total"], "total")
    normalized_taxes = _normalize_tax_inclusion(tuple(taxes), subtotal, total)
    receipt = Receipt(
        source=source,
        merchant=_nonempty_string(document["merchant"], "merchant"),
        purchased_at=purchased_at,
        items=tuple(items),
        independent_discounts=independent_discounts,
        subtotal=subtotal,
        taxes=normalized_taxes,
        total=total,
        payment_label=payment_label,
        credit_account=settings.credit_account(payment_label),
        payment_amount=payment_amount,
        payment_adjustments=payment_adjustments,
    )
    return replace(receipt, warnings=_validate_receipt(receipt, settings))


def _source_reference(source: Path | str, base_dir: Path | None = None) -> str:
    raw_source = str(source)
    if raw_source.startswith("gs://"):
        reference = raw_source
    else:
        base = (base_dir or Path.cwd()).resolve()
        reference = Path(os.path.relpath(Path(raw_source).resolve(), base)).as_posix()
    if "\r" in reference or "\n" in reference:
        raise ReceiptTxnError("source参照に改行は使用できません")
    return reference


def render_transactions(receipts: Iterable[Receipt], settings: ReceiptSettings) -> str:
    blocks: list[str] = []
    for receipt in sorted(
        receipts,
        key=lambda value: (value.purchased_at.isoformat(), value.merchant, str(value.source)),
    ):
        lines = [
            f"{receipt.purchased_at.date().isoformat()}  '{receipt.merchant}",
            f"    ; source: {_source_reference(receipt.source)}",
        ]
        posting_total = 0
        for item_index, item in enumerate(receipt.items):
            comment = item.name
            if item.discounts:
                details = ", ".join(
                    f"{discount.label} {discount.amount} JPY" for discount in item.discounts
                )
                comment = f"{comment} / 割引: {details}"
            if item_index == 0 and receipt.warnings:
                comment = f"{comment} / WARN: {'; '.join(receipt.warnings)}"
            lines.append(f"    {item.expense_account}  {item.net_amount} JPY     ; {comment}")
            posting_total += item.net_amount
        for discount in receipt.independent_discounts:
            lines.append(
                f"    {settings.expense_account}  {discount.amount} JPY     ; 割引: {discount.label}"
            )
            posting_total += discount.amount
        for tax in receipt.taxes:
            lines.append(f"    {settings.tax_accounts[tax.rate]}  {tax.amount} JPY")
            posting_total += tax.amount
            if tax.included:
                lines.append(f"    {settings.included_tax_offset_account}  {-tax.amount} JPY")
                posting_total -= tax.amount
        for adjustment in receipt.payment_adjustments:
            lines.append(
                f"    {settings.payment_adjustment_account}  {adjustment.amount} JPY"
                f"     ; 支払調整: {adjustment.label}"
            )
            posting_total += adjustment.amount
        lines.append(f"    {receipt.credit_account}  {-posting_total} JPY")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def default_output_path(executed_at: datetime) -> Path:
    return Path(".tmp") / f"Receipts-{executed_at.strftime('%Y%m%d-%H%M%S')}.txn"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="レシート画像または再帰走査するディレクトリ")
    parser.add_argument("--output", type=Path, help="出力txnの完全なパス（既定: .tmp/Receipts-実行日時.txn）")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="勘定・支払方法設定JSON")
    parser.add_argument("--credentials", type=Path, help="サービスアカウントJSON（省略時: ADC）")
    parser.add_argument(
        "--ocr-cache", type=Path, default=Path(".tmp/receipt-ocr-cache"),
        help="OCRテキストキャッシュ先",
    )
    parser.add_argument("--no-ocr-cache", action="store_true", help="OCRキャッシュを読み書きしない")
    parser.add_argument("--model", default=DEFAULT_GENAI_MODEL, help="使用するGeminiモデルID")
    parser.add_argument(
        "--project", default=os.environ.get("GOOGLE_CLOUD_PROJECT"),
        help="Vertex AIのGoogle Cloudプロジェクト（既定: GOOGLE_CLOUD_PROJECT）",
    )
    parser.add_argument(
        "--location", default=os.environ.get("GOOGLE_CLOUD_LOCATION", "global"),
        help="Vertex AIロケーション（既定: GOOGLE_CLOUD_LOCATIONまたはglobal）",
    )
    parser.add_argument(
        "--genai-cache", type=Path, default=Path(".tmp/receipt-genai-cache"),
        help="Gemini構造化応答キャッシュ先",
    )
    parser.add_argument("--no-genai-cache", action="store_true", help="Geminiキャッシュを読み書きしない")
    parser.add_argument("--overwrite", action="store_true", help="既存の出力txnを原子的に置換する")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    vision_client = None
    genai_client = None
    receipts: list[Receipt] = []
    output: Path | None = None
    wrote_output = False
    written_count = 0
    try:
        settings = load_settings(args.config)
        output = args.output or default_output_path(datetime.now().astimezone())
        if output.suffix.lower() != ".txn":
            raise ReceiptTxnError(f"出力は.txnファイルで指定してください: {output}")
        if output.exists() and not args.overwrite:
            raise ReceiptTxnError(f"出力ファイルが既に存在します: {output}")
        images = find_images(args.inputs)
        vision_module = None
        genai_types = None

        def detector(path: Path) -> str:
            nonlocal vision_client, vision_module
            if vision_client is None:
                vision_client, vision_module = build_vision_client(args.credentials)
            return detect_document_text(path, vision_client, vision_module)

        def structured_extractor(path: Path, ocr_text: str) -> dict[str, Any]:
            nonlocal genai_client, genai_types
            if not args.project:
                raise ReceiptTxnError(
                    "--projectまたはGOOGLE_CLOUD_PROJECTを指定してください"
                )
            if genai_client is None:
                genai_client, genai_types = build_genai_client(
                    args.project, args.location, args.credentials
                )
            return extract_structured_receipt(
                path, ocr_text, genai_client, genai_types, args.model, settings
            )

        ocr_cached_count = 0
        genai_cached_count = 0
        for image in images:
            text, ocr_cached = ocr_with_cache(
                image, args.ocr_cache, detector, use_cache=not args.no_ocr_cache
            )
            ocr_cached_count += int(ocr_cached)
            document, genai_cached = genai_with_cache(
                image,
                text,
                args.genai_cache,
                structured_extractor,
                model=args.model,
                expense_account_digest=settings.expense_account_digest,
                use_cache=not args.no_genai_cache,
            )
            genai_cached_count += int(genai_cached)
            receipt = parse_structured_receipt(document, image, settings)
            receipts.append(receipt)
            _atomic_write(
                output,
                render_transactions(receipts, settings).encode("utf-8"),
                overwrite=args.overwrite or wrote_output,
            )
            wrote_output = True
            written_count = len(receipts)
            print(
                f"PARSED {image} "
                f"ocr_cached={str(ocr_cached).lower()} "
                f"genai_cached={str(genai_cached).lower()} "
                f"warnings={len(receipt.warnings)}"
            )
        print(
            f"SUMMARY images={len(images)} "
            f"ocr_requests={len(images) - ocr_cached_count} ocr_cached={ocr_cached_count} "
            f"genai_requests={len(images) - genai_cached_count} "
            f"genai_cached={genai_cached_count} transactions={len(receipts)} "
            f"warnings={sum(len(receipt.warnings) for receipt in receipts)} output={output}"
        )
        return 0
    except (ReceiptTxnError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if wrote_output and output is not None:
            print(f"PARTIAL transactions={written_count} output={output}", file=sys.stderr)
        return 2
    except Exception as exc:  # Googleクライアント例外をCLIエラーへ変換する。
        print(f"error: Google API request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        if wrote_output and output is not None:
            print(f"PARTIAL transactions={written_count} output={output}", file=sys.stderr)
        return 2
    finally:
        if vision_client is not None and hasattr(vision_client, "close"):
            vision_client.close()
        if genai_client is not None and hasattr(genai_client, "close"):
            genai_client.close()


if __name__ == "__main__":
    raise SystemExit(main())
