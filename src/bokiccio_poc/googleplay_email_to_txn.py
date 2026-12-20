#!/usr/bin/env python3
"""Google Playの日本語注文明細EMLをTackler txn形式へ変換する。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable

from .paths import config_path


DEFAULT_CONFIG_PATH = config_path("googleplay_email_to_txn.json")
TARGET_SENDER = "googleplay-noreply@google.com"
AMOUNT = r"[¥\\]\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
DETAIL_RE = re.compile(
    r"注文番号\s*:\s*(\S+)\s+注文日\s*:\s*(.*?)\s+"
    r"アイテム\s+価格\s+(.*?)\s+合計\s*:\s*(.*?)\s+"
    r"\(消費税\s+(.*?)\s+込み\)\s+お支払い方法\s*:\s*(.*?)\s*"
    r"(?=Play\s+ポイントを獲得しました|ご不明な点がありましたら、|$)"
)
POINT_EXCHANGE_MARKER = "Google Play ポイントを利用して、Play クレジットを獲得しました。"
POINT_EXCHANGE_RE = re.compile(
    re.escape(POINT_EXCHANGE_MARKER)
    + r"\s+注文番号\s*:\s*(GPP\.[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{5})"
    r"\s+注文日\s*:\s*(.*?)\s+アイテム\s+使用した Play ポイント\s+"
    rf"({AMOUNT})\s+分の Google Play クレジット\s+"
    r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\s+有効期限\s*:\s*([0-9/]+)\s*"
    r"(?=ご不明な点がありましたら、|$)"
)


class GooglePlayTxnError(RuntimeError):
    """設定、対象メール、または出力を安全に処理できない場合のエラー。"""


@dataclass(frozen=True)
class SellerRule:
    transaction_name: str
    expense_account: str


@dataclass(frozen=True)
class PointExchangeSettings:
    transaction_name: str
    credit_account: str
    offset_account: str


@dataclass(frozen=True)
class GooglePlaySettings:
    transaction_name: str
    default_expense_account: str
    tax_account: str
    included_tax_account: str
    payment_accounts: dict[str, str]
    seller_rules: dict[str, SellerRule]
    payment_priority: tuple[str, ...] = ()
    point_exchange: PointExchangeSettings | None = None


@dataclass(frozen=True)
class GooglePlayItem:
    title: str
    price: int


@dataclass(frozen=True)
class GooglePlayPayment:
    method: str
    amount: int


@dataclass(frozen=True)
class GooglePlayPurchase:
    order_number: str
    purchased_at: datetime
    seller: str
    items: tuple[GooglePlayItem, ...]
    total: int
    tax: int
    payments: tuple[GooglePlayPayment, ...]
    source: Path = field(compare=False)


@dataclass(frozen=True)
class GooglePlayPointExchange:
    order_number: str
    purchased_at: datetime
    credit: int
    points_used: int
    expires_at: datetime
    source: Path = field(compare=False)


GooglePlayTransaction = GooglePlayPurchase | GooglePlayPointExchange


@dataclass(frozen=True)
class ReadResult:
    purchases: list[GooglePlayTransaction]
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
        if tag in {"script", "style"}:
            self._hidden_depth += 1
        elif not self._hidden_depth and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._hidden_depth = max(0, self._hidden_depth - 1)
        elif not self._hidden_depth and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.parts.append(data)


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _nonempty_string(value: object, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GooglePlayTxnError(f"{location} は空でない文字列で指定してください")
    if any(character in value for character in ("\n", "\r", "\u2028", "\u2029")):
        raise GooglePlayTxnError(f"{location} に改行は指定できません")
    return value.strip()


def load_settings(path: str | Path = DEFAULT_CONFIG_PATH) -> GooglePlaySettings:
    config_path = Path(path)
    try:
        document = json.loads(config_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GooglePlayTxnError(f"UTF-8の設定JSONを解釈できません: {config_path}: {exc}") from exc
    if not isinstance(document, dict) or document.get("version") != 1:
        raise GooglePlayTxnError("設定JSONはversionが1のオブジェクトで指定してください")
    raw_accounts = document.get("payment_accounts")
    if not isinstance(raw_accounts, dict) or not raw_accounts:
        raise GooglePlayTxnError("payment_accounts は1件以上のオブジェクトで指定してください")
    accounts = {
        _normalize(_nonempty_string(method, "payment_accountsの支払方法")):
        _nonempty_string(account, f"payment_accounts[{method!r}]")
        for method, account in raw_accounts.items()
    }
    raw_priority = document.get("payment_priority", [])
    if not isinstance(raw_priority, list):
        raise GooglePlayTxnError("payment_priority は配列で指定してください")
    payment_priority = tuple(
        _normalize(_nonempty_string(method, "payment_priorityの支払方法"))
        for method in raw_priority
    )
    if len(set(payment_priority)) != len(payment_priority):
        raise GooglePlayTxnError("payment_priority の支払方法が重複しています")
    if any(method not in accounts for method in payment_priority):
        raise GooglePlayTxnError("payment_priority にpayment_accounts未登録の支払方法があります")
    raw_rules = document.get("seller_rules", {})
    if not isinstance(raw_rules, dict):
        raise GooglePlayTxnError("seller_rules はオブジェクトで指定してください")
    rules: dict[str, SellerRule] = {}
    for seller, rule in raw_rules.items():
        name = _normalize(_nonempty_string(seller, "seller_rulesの購入元"))
        if not isinstance(rule, dict):
            raise GooglePlayTxnError(f"seller_rules[{seller!r}] はオブジェクトで指定してください")
        rules[name] = SellerRule(
            _nonempty_string(rule.get("transaction_name"), f"seller_rules[{seller!r}].transaction_name"),
            _nonempty_string(rule.get("expense_account"), f"seller_rules[{seller!r}].expense_account"),
        )
    point_exchange = None
    if "point_exchange" in document:
        raw_exchange = document["point_exchange"]
        if not isinstance(raw_exchange, dict):
            raise GooglePlayTxnError("point_exchange はオブジェクトで指定してください")
        point_exchange = PointExchangeSettings(
            _nonempty_string(raw_exchange.get("transaction_name"), "point_exchange.transaction_name"),
            _nonempty_string(raw_exchange.get("credit_account"), "point_exchange.credit_account"),
            _nonempty_string(raw_exchange.get("offset_account"), "point_exchange.offset_account"),
        )
    return GooglePlaySettings(
        transaction_name=_nonempty_string(document.get("transaction_name"), "transaction_name"),
        default_expense_account=_nonempty_string(
            document.get("default_expense_account"), "default_expense_account"
        ),
        tax_account=_nonempty_string(document.get("tax_account"), "tax_account"),
        included_tax_account=_nonempty_string(
            document.get("included_tax_account"), "included_tax_account"
        ),
        payment_accounts=accounts,
        seller_rules=rules,
        point_exchange=point_exchange,
        payment_priority=payment_priority,
    )


def find_eml_files(inputs: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for path in inputs:
        if not path.exists():
            raise GooglePlayTxnError(f"入力が見つかりません: {path}")
        if path.is_file() and path.suffix.lower() == ".eml":
            found.append(path)
        elif path.is_dir():
            found.extend(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() == ".eml")
        else:
            raise GooglePlayTxnError(f"EMLファイルまたはディレクトリではありません: {path}")
    return sorted({path.resolve() for path in found})


def _is_target_message(message: EmailMessage) -> bool:
    sender = parseaddr(str(message.get("From", "")))[1].lower()
    subject = _normalize(str(message.get("Subject", "")))
    return sender == TARGET_SENDER and subject.startswith("Google Play のご注文明細")


def _message_text(message: EmailMessage, source: Path) -> str:
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None:
        raise GooglePlayTxnError(f"注文明細メールに本文がありません: {source}")
    try:
        content = body.get_content()
    except (LookupError, UnicodeError) as exc:
        raise GooglePlayTxnError(f"本文をデコードできません: {source}") from exc
    if not isinstance(content, str):
        raise GooglePlayTxnError(f"本文を文字列として取得できません: {source}")
    if body.get_content_type() == "text/plain" and str(body.get_param("format", "")).lower() == "flowed":
        delsp = str(body.get_param("delsp", "no")).lower() == "yes"
        lines: list[str] = []
        pending = ""
        for line in content.splitlines():
            # format=flowedのspace-stuffingを取り除き、soft breakだけを復元する。
            if line.startswith(" "):
                line = line[1:]
            soft_break = line.endswith(" ") and line != "-- "
            pending += line[:-1] if soft_break and delsp else line
            if not soft_break:
                lines.append(pending)
                pending = ""
        if pending:
            lines.append(pending)
        content = "\n".join(lines)
    if body.get_content_type() == "text/html":
        parser = _VisibleTextParser()
        parser.feed(content)
        content = "".join(parser.parts)
    return content


def _yen(value: str, source: Path) -> int:
    match = re.fullmatch(AMOUNT, value)
    if not match:
        raise GooglePlayTxnError(f"JPY金額を解釈できません: {source}: {value!r}")
    return int(match.group(1).replace(",", ""))


def _parse_payments(
    text: str, total: int, source: Path, settings: GooglePlaySettings
) -> tuple[GooglePlayPayment, ...]:
    if text in settings.payment_accounts:
        return (GooglePlayPayment(text, total),)
    if ":" not in text:
        raise GooglePlayTxnError(f"設定にない支払方法です: {source}: {text!r}")
    payment_re = re.compile(rf"([^:]+?)\s*:\s*({AMOUNT})(?=\s|$)")
    payments: dict[str, GooglePlayPayment] = {}
    remaining = text
    while remaining:
        match = payment_re.match(remaining)
        if not match:
            raise GooglePlayTxnError(f"支払内訳を解釈できません: {source}: {remaining!r}")
        method, raw_amount, _amount = match.groups()
        method = method.strip()
        if method not in settings.payment_accounts:
            raise GooglePlayTxnError(f"設定にない支払方法です: {source}: {method!r}")
        if method in payments:
            raise GooglePlayTxnError(f"支払内訳の支払方法が重複しています: {source}: {method!r}")
        payments[method] = GooglePlayPayment(method, _yen(raw_amount, source))
        remaining = remaining[match.end():].strip()
    if sum(payment.amount for payment in payments.values()) != total:
        raise GooglePlayTxnError(f"支払内訳の合計と注文合計が一致しません: {source}")
    # 記載順に依存せず、同一注文の同一内訳を重複排除できるようにする。
    return tuple(payments[method] for method in sorted(payments))


def parse_purchase_text(
    text: str, source: Path, settings: GooglePlaySettings
) -> GooglePlayTransaction:
    text = _normalize(text)
    if POINT_EXCHANGE_MARKER in text:
        return _parse_point_exchange(text, source, settings)
    sellers = re.findall(
        r"Google Play\s+での\s+(.+?)\s+からの(購入が完了しました|定期購入が更新されました)。",
        text,
    )
    sellers.extend(
        (seller, "定期購入が更新されました")
        for seller in re.findall(
            r"Google Play\s+での\s*「([^「」]+)」\s*の定期購入を継続し、請求が発生しました。",
            text,
        )
    )
    details = list(DETAIL_RE.finditer(text))
    if len(sellers) != 1 or len(details) != 1:
        raise GooglePlayTxnError(f"注文明細の項目が不足・重複しているか未対応の形式です: {source}")
    # 正規表現の一部だけに一致する壊れた明細や複数明細を受け入れない。
    for label in ("注文番号", "注文日", "合計", "お支払い方法"):
        if len(re.findall(rf"{label}\s*:", text)) != 1:
            raise GooglePlayTxnError(f"項目が重複しています: {source}: {label}")
    order_number, raw_date, raw_items, raw_total, raw_tax, method = details[0].groups()
    seller, purchase_kind = sellers[0]
    is_subscription = purchase_kind == "定期購入が更新されました"
    if is_subscription:
        # 更新通知のアカウント欄は注文日時に含めず、月額表示は今回の請求額として読む。
        raw_date = re.sub(r"\s+お客様のアカウント\s*:\s*\S+$", "", raw_date)
        subscription_item = re.fullmatch(rf"(.+?\s+{AMOUNT})/月\s+定期購入の自動更新", raw_items)
        subscription_total = re.fullmatch(rf"({AMOUNT})/月", raw_total)
        if subscription_item is None or subscription_total is None:
            raise GooglePlayTxnError(f"定期購入の商品価格・月額合計を解釈できません: {source}")
        raw_items = subscription_item.group(1)
        raw_total = subscription_total.group(1)
    order_prefix = r"(?:GPA|SOP)" if is_subscription else "GPA"
    if not re.fullmatch(rf"{order_prefix}\.[0-9]{{4}}-[0-9]{{4}}-[0-9]{{4}}-[0-9]{{5}}(?:\.\.[0-9]+)?", order_number):
        raise GooglePlayTxnError(f"注文番号を解釈できません: {source}: {order_number!r}")
    try:
        purchased_at = datetime.strptime(raw_date, "%Y/%m/%d %H:%M:%S JST")
    except ValueError as exc:
        raise GooglePlayTxnError(f"JSTの注文日時を解釈できません: {source}: {raw_date!r}") from exc

    items: list[GooglePlayItem] = []
    remaining = raw_items
    item_re = re.compile(rf"(.+?)\s+({AMOUNT})(?=\s|$)")
    while remaining:
        match = item_re.match(remaining)
        if not match:
            raise GooglePlayTxnError(f"商品名・JPY価格を解釈できません: {source}: {remaining!r}")
        title, raw_price, _amount = match.groups()
        if re.search(r"[¥\\$€]|(?:USD|EUR|JPY)\b", title):
            raise GooglePlayTxnError(f"未対応の価格・商品形式です: {source}: {title!r}")
        price = _yen(raw_price, source)
        items.append(GooglePlayItem(title=title, price=price))
        remaining = remaining[match.end():].strip()
    total, tax = _yen(raw_total, source), _yen(raw_tax, source)
    if not items or sum(item.price for item in items) != total:
        raise GooglePlayTxnError(f"商品価格の合計と注文合計が一致しません: {source}")
    if not 0 <= tax <= total:
        raise GooglePlayTxnError(f"内税額が注文合計の範囲外です: {source}")
    payments = _parse_payments(method, total, source, settings)
    return GooglePlayPurchase(
        order_number, purchased_at, seller, tuple(items), total, tax, payments, source
    )


def _parse_point_exchange(
    text: str, source: Path, settings: GooglePlaySettings
) -> GooglePlayPointExchange:
    if settings.point_exchange is None:
        raise GooglePlayTxnError(f"ポイント交換の設定がありません: {source}: point_exchange")
    matches = list(POINT_EXCHANGE_RE.finditer(text))
    if len(matches) != 1 or text.count(POINT_EXCHANGE_MARKER) != 1 or DETAIL_RE.search(text):
        raise GooglePlayTxnError(f"ポイント交換の項目が不足・重複しているか未対応の形式です: {source}")
    for label in ("注文番号", "注文日", "有効期限"):
        if len(re.findall(rf"{label}\s*:", text)) != 1:
            raise GooglePlayTxnError(f"項目が重複しています: {source}: {label}")
    order_number, raw_date, raw_credit, _amount, raw_points, raw_expiry = matches[0].groups()
    try:
        purchased_at = datetime.strptime(raw_date, "%Y/%m/%d %H:%M:%S JST")
        expires_at = datetime.strptime(raw_expiry, "%Y/%m/%d")
    except ValueError as exc:
        raise GooglePlayTxnError(f"ポイント交換のJST注文日時・有効期限を解釈できません: {source}") from exc
    credit = _yen(raw_credit, source)
    points_used = int(raw_points.replace(",", ""))
    if credit <= 0 or points_used <= 0 or expires_at.date() < purchased_at.date():
        raise GooglePlayTxnError(f"ポイント交換の金額・使用ポイント・有効期限が不正です: {source}")
    return GooglePlayPointExchange(
        order_number, purchased_at, credit, points_used, expires_at, source
    )


def read_purchases(paths: Iterable[Path], settings: GooglePlaySettings) -> ReadResult:
    purchases: dict[str, GooglePlayTransaction] = {}
    selected = ignored = duplicates = 0
    parser = BytesParser(policy=policy.default)
    for path in paths:
        try:
            message = parser.parsebytes(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise GooglePlayTxnError(f"EMLを読み込めません: {path}: {exc}") from exc
        if not _is_target_message(message):
            ignored += 1
            continue
        purchase = parse_purchase_text(_message_text(message, path), path, settings)
        previous = purchases.get(purchase.order_number)
        if previous is not None:
            if previous != purchase:
                raise GooglePlayTxnError(
                    f"同じ注文番号の明細が一致しません: {purchase.order_number}: {previous.source}, {path}"
                )
            duplicates += 1
            continue
        purchases[purchase.order_number] = purchase
        selected += 1
    ordered = sorted(purchases.values(), key=lambda p: (p.purchased_at, p.order_number))
    return ReadResult(ordered, selected, ignored, duplicates)


def render_transactions(
    purchases: Iterable[GooglePlayTransaction], settings: GooglePlaySettings
) -> str:
    blocks: list[str] = []
    for purchase in sorted(purchases, key=lambda p: (p.purchased_at, p.order_number)):
        if isinstance(purchase, GooglePlayPointExchange):
            exchange = settings.point_exchange
            if exchange is None:
                raise GooglePlayTxnError("ポイント交換の設定がありません: point_exchange")
            lines = [f"{purchase.purchased_at.date().isoformat()}  '{exchange.transaction_name}"]
            lines.append(f"    ; Google Play 注文番号: {purchase.order_number} / ポイント交換")
            lines.append(
                f"    ; 使用ポイント: {purchase.points_used} / 有効期限: {purchase.expires_at:%Y/%m/%d}"
            )
            lines.append(f"    {exchange.credit_account}  {purchase.credit} JPY")
            lines.append(f"    {exchange.offset_account}  {-purchase.credit} JPY")
            blocks.append("\n".join(lines))
            continue
        rule = settings.seller_rules.get(purchase.seller)
        name = rule.transaction_name if rule else settings.transaction_name
        account = rule.expense_account if rule else settings.default_expense_account
        lines = [f"{purchase.purchased_at.date().isoformat()}  '{name}"]
        lines.append(f"    ; Google Play 注文番号: {purchase.order_number} / {purchase.seller}")
        lines.extend(f"    {account}  {item.price} JPY  ; {item.title}" for item in purchase.items)
        if purchase.tax:
            lines.append(f"    {settings.tax_account}  {purchase.tax} JPY")
            lines.append(f"    {settings.included_tax_account}  -{purchase.tax} JPY")
        priorities = {method: index for index, method in enumerate(settings.payment_priority)}
        for payment in sorted(
            purchase.payments,
            key=lambda value: (priorities.get(value.method, len(priorities)), value.method),
        ):
            if payment.amount or len(purchase.payments) == 1:
                lines.append(f"    {settings.payment_accounts[payment.method]}  {-payment.amount} JPY")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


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
            raise GooglePlayTxnError(f"出力ファイルが既に存在します: {path}") from exc
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs", nargs="*", type=Path, default=[Path(".tmp/gmail-googleplay-export")],
        help="EMLファイルまたは再帰走査するディレクトリ（既定: .tmp/gmail-googleplay-export）",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="勘定・購入元設定JSON")
    parser.add_argument("--output-dir", type=Path, default=Path(".tmp"), help="出力先（既定: .tmp）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(args.config)
        result = read_purchases(find_eml_files(args.inputs), settings)
        if not result.purchases:
            raise GooglePlayTxnError("Google Playの注文明細メールが見つかりません")
        destination = args.output_dir / f"GooglePlay-{datetime.now().astimezone():%Y%m%d-%H%M%S}.txn"
        write_new_file(destination, render_transactions(result.purchases, settings))
        print(
            f"SUMMARY transactions={len(result.purchases)} "
            f"items={sum(1 if isinstance(p, GooglePlayPointExchange) else len(p.items) for p in result.purchases)} "
            f"selected_messages={result.selected_messages} ignored_messages={result.ignored_messages} "
            f"duplicate_messages={result.duplicate_messages} output={destination}"
        )
        return 0
    except (GooglePlayTxnError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
