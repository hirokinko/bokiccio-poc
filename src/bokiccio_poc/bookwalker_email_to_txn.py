#!/usr/bin/env python3
"""BOOK☆WALKERの購入確定EMLをTackler txn形式へ変換する。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable

from .eml_common import message_identity
from .paths import config_path


DEFAULT_CONFIG_PATH = config_path("bookwalker_email_to_txn.json")
TARGET_SENDER = "noreply@bookwalker.jp"
SUBJECT_PREFIX = "[BOOK☆WALKER]"
SUBJECT_MARKERS = ("ご購入", "お支払い完了", "Order Confirmation")
FIELD_RE = re.compile(r"^■\s*(.+?)\s*:\s*(.*?)\s*$")
PRICE_RE = re.compile(r"^([0-9][0-9,]*)円\(\+税\)$")
YEN_RE = re.compile(r"^(-?)([0-9][0-9,]*)円$")


class BookwalkerTxnError(RuntimeError):
    """設定、対象メール、または出力を安全に処理できない場合のエラー。"""


@dataclass(frozen=True)
class TitleRule:
    starts_with: tuple[str, ...]
    account: str
    display_name: str | None


@dataclass(frozen=True)
class BookwalkerSettings:
    transaction_name: str
    default_expense_account: str
    tax_account: str
    coin_account: str
    payment_accounts: dict[str, str]
    title_rules: tuple[TitleRule, ...]


@dataclass(frozen=True)
class BookwalkerItem:
    title: str
    price: int
    account: str
    display_name: str


@dataclass(frozen=True)
class BookwalkerPurchase:
    purchased_at: datetime
    items: tuple[BookwalkerItem, ...]
    tax: int
    coin_usage: int
    payment: int
    payment_account: str
    source: Path
    possible_deposit: bool = False


@dataclass(frozen=True)
class ReadResult:
    purchases: list[BookwalkerPurchase]
    selected_messages: int
    ignored_messages: int
    duplicate_messages: int


class _VisibleTextParser(HTMLParser):
    _BLOCK_TAGS = {"br", "div", "li", "p", "table", "td", "th", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._hidden_depth += 1
        elif not self._hidden_depth and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._hidden_depth = max(0, self._hidden_depth - 1)
        elif not self._hidden_depth and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.parts.append(data)


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value)


def _nonempty_string(value: object, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BookwalkerTxnError(f"{location} は空でない文字列で指定してください")
    normalized = value.strip()
    if "\n" in normalized or "\r" in normalized:
        raise BookwalkerTxnError(f"{location} に改行は指定できません")
    return normalized


def load_settings(path: str | Path = DEFAULT_CONFIG_PATH) -> BookwalkerSettings:
    config_path = Path(path)
    try:
        document = json.loads(config_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise BookwalkerTxnError(f"設定はUTF-8で保存してください: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise BookwalkerTxnError(
            f"設定JSONが不正です: {config_path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(document, dict):
        raise BookwalkerTxnError(f"設定JSONのルートはオブジェクトで指定してください: {config_path}")
    if document.get("version") != 1:
        raise BookwalkerTxnError(f"設定のversionは1を指定してください: {config_path}")

    raw_payment_accounts = document.get("payment_accounts")
    if not isinstance(raw_payment_accounts, dict) or not raw_payment_accounts:
        raise BookwalkerTxnError("payment_accounts は1件以上のオブジェクトで指定してください")
    payment_accounts = {
        _normalize(_nonempty_string(method, "payment_accountsの支払方法")):
        _nonempty_string(account, f"payment_accounts[{method!r}]")
        for method, account in raw_payment_accounts.items()
    }

    raw_rules = document.get("title_rules", [])
    if not isinstance(raw_rules, list):
        raise BookwalkerTxnError("title_rules は配列で指定してください")
    rules: list[TitleRule] = []
    for index, raw_rule in enumerate(raw_rules):
        location = f"title_rules[{index}]"
        if not isinstance(raw_rule, dict):
            raise BookwalkerTxnError(f"{location} はオブジェクトで指定してください")
        raw_prefixes = raw_rule.get("starts_with")
        if not isinstance(raw_prefixes, list) or not raw_prefixes:
            raise BookwalkerTxnError(f"{location}.starts_with は1件以上の配列で指定してください")
        starts_with = tuple(
            _normalize(_nonempty_string(value, f"{location}.starts_with"))
            for value in raw_prefixes
        )
        display_name_value = raw_rule.get("display_name")
        display_name = (
            None if display_name_value is None
            else _nonempty_string(display_name_value, f"{location}.display_name")
        )
        rules.append(
            TitleRule(
                starts_with=starts_with,
                account=_nonempty_string(raw_rule.get("account"), f"{location}.account"),
                display_name=display_name,
            )
        )

    return BookwalkerSettings(
        transaction_name=_nonempty_string(document.get("transaction_name"), "transaction_name"),
        default_expense_account=_nonempty_string(
            document.get("default_expense_account"), "default_expense_account"
        ),
        tax_account=_nonempty_string(document.get("tax_account"), "tax_account"),
        coin_account=_nonempty_string(document.get("coin_account"), "coin_account"),
        payment_accounts=payment_accounts,
        title_rules=tuple(rules),
    )


def find_eml_files(inputs: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for input_path in inputs:
        if not input_path.exists():
            raise BookwalkerTxnError(f"入力が見つかりません: {input_path}")
        if input_path.is_file():
            if input_path.suffix.lower() != ".eml":
                raise BookwalkerTxnError(f".emlファイルではありません: {input_path}")
            found.append(input_path)
        elif input_path.is_dir():
            found.extend(
                path for path in input_path.rglob("*")
                if path.is_file() and path.suffix.lower() == ".eml"
            )
        else:
            raise BookwalkerTxnError(f"通常ファイルまたはディレクトリではありません: {input_path}")
    return sorted(set(path.resolve() for path in found))


def _is_target_message(message: EmailMessage) -> bool:
    sender = parseaddr(str(message.get("From", "")))[1].lower()
    subject = _normalize(str(message.get("Subject", "")))
    return (
        sender == TARGET_SENDER
        and subject.startswith(SUBJECT_PREFIX)
        and any(marker in subject for marker in SUBJECT_MARKERS)
    )


def _message_text(message: EmailMessage, source: Path) -> str:
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None:
        raise BookwalkerTxnError(f"購入確定メールに本文がありません: {source}")
    try:
        content = body.get_content()
    except (LookupError, UnicodeError) as exc:
        raise BookwalkerTxnError(f"本文をデコードできません: {source}") from exc
    if not isinstance(content, str):
        raise BookwalkerTxnError(f"本文を文字列として取得できません: {source}")
    if body.get_content_type() == "text/html":
        parser = _VisibleTextParser()
        parser.feed(content)
        content = "".join(parser.parts)
    return _normalize(content).replace("\r\n", "\n").replace("\r", "\n")


def _yen(value: str, field: str, source: Path, *, allow_negative: bool = False) -> int:
    match = YEN_RE.fullmatch(value.replace(" ", ""))
    if not match:
        raise BookwalkerTxnError(f"{field}を解釈できません: {source}: {value!r}")
    amount = int(match.group(2).replace(",", ""))
    if match.group(1):
        amount = -amount
    if amount < 0 and not allow_negative:
        raise BookwalkerTxnError(f"{field}に負数は指定できません: {source}: {amount}")
    return amount


def _classify_item(title: str, price: int, settings: BookwalkerSettings) -> BookwalkerItem:
    normalized_title = _normalize(title)
    for rule in settings.title_rules:
        if normalized_title.startswith(rule.starts_with):
            return BookwalkerItem(
                title=title,
                price=price,
                account=rule.account,
                display_name=rule.display_name or title,
            )
    return BookwalkerItem(
        title=title,
        price=price,
        account=settings.default_expense_account,
        display_name=title,
    )


def parse_purchase_text(
    text: str, source: Path, settings: BookwalkerSettings
) -> BookwalkerPurchase:
    text = _normalize(text).replace("\r\n", "\n").replace("\r", "\n")
    japanese_text = text.split("↓ English ↓", 1)[0]
    fields: list[tuple[str, str]] = []
    for raw_line in japanese_text.splitlines():
        match = FIELD_RE.fullmatch(raw_line.strip())
        if match:
            fields.append((match.group(1).strip(), match.group(2).strip()))

    raw_items: list[tuple[str, int]] = []
    pending_title: str | None = None
    totals: dict[str, str] = {}
    for name, value in fields:
        if name == "商品名":
            if pending_title is not None:
                raise BookwalkerTxnError(f"商品価格が不足しています: {source}: {pending_title!r}")
            pending_title = _nonempty_string(value, f"{source}:商品名")
        elif name == "価格":
            if pending_title is None:
                raise BookwalkerTxnError(f"商品名のない価格があります: {source}")
            match = PRICE_RE.fullmatch(value.replace(" ", ""))
            if not match:
                raise BookwalkerTxnError(f"価格を解釈できません: {source}: {value!r}")
            price = int(match.group(1).replace(",", ""))
            if price <= 0:
                raise BookwalkerTxnError(f"価格は正の整数である必要があります: {source}: {price}")
            raw_items.append((pending_title, price))
            pending_title = None
        elif name in {
            "商品合計金額", "消費税額", "お買い物金額合計",
            "コイン利用(1コイン=1円)", "お支払合計", "決済日時", "購入日時", "お支払い方法",
        }:
            if name in totals:
                raise BookwalkerTxnError(f"項目が重複しています: {source}: {name}")
            totals[name] = value

    if pending_title is not None:
        raise BookwalkerTxnError(f"商品価格が不足しています: {source}: {pending_title!r}")
    if not raw_items:
        raise BookwalkerTxnError(f"購入確定メールに商品がありません: {source}")
    required = (
        "商品合計金額", "消費税額", "お買い物金額合計",
        "コイン利用(1コイン=1円)", "お支払合計", "お支払い方法",
    )
    missing = [name for name in required if name not in totals]
    if missing:
        raise BookwalkerTxnError(f"購入確定メールの項目が不足しています: {source}: {', '.join(missing)}")

    subtotal = _yen(totals["商品合計金額"].replace("(+税)", ""), "商品合計金額", source)
    tax = _yen(totals["消費税額"], "消費税額", source)
    total = _yen(totals["お買い物金額合計"], "お買い物金額合計", source)
    raw_coin = _yen(
        totals["コイン利用(1コイン=1円)"], "コイン利用", source, allow_negative=True
    )
    if raw_coin > 0:
        raise BookwalkerTxnError(f"コイン利用は0以下である必要があります: {source}: {raw_coin}")
    coin_usage = -raw_coin
    payment = _yen(totals["お支払合計"], "お支払合計", source)
    if sum(price for _title, price in raw_items) != subtotal:
        raise BookwalkerTxnError(f"商品価格の合計と商品合計金額が一致しません: {source}")
    if subtotal + tax != total:
        raise BookwalkerTxnError(f"商品合計金額と消費税額がお買い物金額合計と一致しません: {source}")
    if total - coin_usage != payment:
        raise BookwalkerTxnError(f"お買い物金額合計とコイン利用がお支払合計と一致しません: {source}")

    possible_deposit = (
        payment > 0
        and totals.get("お支払い方法") == "クレジットカード"
        and "決済日時" not in totals
        and "購入日時" in totals
    )
    date_field = "購入日時" if possible_deposit else "決済日時"
    if date_field not in totals:
        raise BookwalkerTxnError(f"購入確定メールの項目が不足しています: {source}: {date_field}")

    try:
        purchased_at = datetime.strptime(totals[date_field], "%Y/%m/%d %H:%M")
    except ValueError as exc:
        raise BookwalkerTxnError(
            f"{date_field}を解釈できません: {source}: {totals[date_field]!r}"
        ) from exc
    payment_method = _normalize(totals["お支払い方法"])
    payment_account = settings.payment_accounts.get(payment_method)
    if payment_account is None:
        raise BookwalkerTxnError(f"設定にない支払方法です: {source}: {payment_method!r}")

    return BookwalkerPurchase(
        purchased_at=purchased_at,
        items=tuple(_classify_item(title, price, settings) for title, price in raw_items),
        tax=tax,
        coin_usage=coin_usage,
        payment=payment,
        payment_account=payment_account,
        source=source,
        possible_deposit=possible_deposit,
    )


def read_purchases(paths: Iterable[Path], settings: BookwalkerSettings) -> ReadResult:
    purchases: list[BookwalkerPurchase] = []
    selected = ignored = duplicates = 0
    seen_messages: set[str] = set()
    parser = BytesParser(policy=policy.default)
    for path in paths:
        try:
            raw_message = path.read_bytes()
            message = parser.parsebytes(raw_message)
        except (OSError, ValueError) as exc:
            raise BookwalkerTxnError(f"EMLを読み込めません: {path}: {exc}") from exc
        if not _is_target_message(message):
            ignored += 1
            continue
        identity = message_identity(message, raw_message)
        if identity in seen_messages:
            duplicates += 1
            continue
        seen_messages.add(identity)
        selected += 1
        purchases.append(parse_purchase_text(_message_text(message, path), path, settings))
    purchases.sort(key=lambda purchase: (purchase.purchased_at, str(purchase.source)))
    return ReadResult(purchases, selected, ignored, duplicates)


def render_transactions(
    purchases: Iterable[BookwalkerPurchase], settings: BookwalkerSettings
) -> str:
    blocks: list[str] = []
    for purchase in sorted(purchases, key=lambda value: (value.purchased_at, str(value.source))):
        lines = [f"{purchase.purchased_at.date().isoformat()}  '{settings.transaction_name}"]
        if purchase.possible_deposit:
            lines.append("    ; デポジットの可能性あり（購入日時で記録）")
        for item in purchase.items:
            lines.append(f"    {item.account}  {item.price} JPY  ; {item.display_name}")
        if purchase.tax:
            lines.append(f"    {settings.tax_account}  {purchase.tax} JPY")
        if purchase.coin_usage:
            lines.append(f"    {settings.coin_account}  -{purchase.coin_usage} JPY")
        lines.append(f"    {purchase.payment_account}  -{purchase.payment} JPY")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def output_path(output_dir: Path, executed_at: datetime) -> Path:
    return output_dir / f"Bookwalker-{executed_at.strftime('%Y%m%d-%H%M%S')}.txn"


def write_new_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
            temporary_name = handle.name
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o600)
        try:
            os.link(temporary_name, path)
        except FileExistsError as exc:
            raise BookwalkerTxnError(f"出力ファイルが既に存在します: {path}") from exc
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs", nargs="*", type=Path, default=[Path(".tmp/gmail-bookwalker-export")],
        help="EMLファイルまたは再帰走査するディレクトリ（既定: .tmp/gmail-bookwalker-export）",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="勘定・分類設定JSON")
    parser.add_argument("--output-dir", type=Path, default=Path(".tmp"), help="出力先（既定: .tmp）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(args.config)
        paths = find_eml_files(args.inputs)
        result = read_purchases(paths, settings)
        if not result.purchases:
            raise BookwalkerTxnError("BOOK☆WALKERの購入確定メールが見つかりません")
        destination = output_path(args.output_dir, datetime.now().astimezone())
        write_new_file(destination, render_transactions(result.purchases, settings))
        item_count = sum(len(purchase.items) for purchase in result.purchases)
        print(
            f"SUMMARY transactions={len(result.purchases)} items={item_count} "
            f"selected_messages={result.selected_messages} ignored_messages={result.ignored_messages} "
            f"duplicate_messages={result.duplicate_messages} output={destination}"
        )
        return 0
    except (BookwalkerTxnError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
