#!/usr/bin/env python3
"""ヨドバシ・ドット・コムの注文確認EMLをTackler txn形式へ変換する。"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path

from .eml_body_export import EmlBodyExportError, extract_body, find_eml_files
from .matsui_email_to_txn import MatsuiTxnError, write_new_file


SENDER = "thanks_gochuumon@yodobashi.com"
SUBJECT = "ヨドバシ・ドット・コム:ご注文ありがとうございます"
YEN = r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+) *円"
CARD = "クレジットカード"
POINTS = "ゴールドポイント"


class YodobashiTxnError(RuntimeError):
    """注文の形式や金額に矛盾があり変換できない場合のエラー。"""


@dataclass(frozen=True, order=True)
class Item:
    name: str
    quantity: int
    amount: int


@dataclass(frozen=True)
class Order:
    number: str
    ordered_on: date
    items: tuple[Item, ...]
    shipping: int
    card_payment: int
    points_payment: int


def match_field(pattern: str, body: str, label: str) -> re.Match[str]:
    matches = list(re.finditer(pattern, body, re.MULTILINE))
    if len(matches) != 1:
        raise YodobashiTxnError(f"{label}を1件取得できません")
    return matches[0]


def amount(value: str) -> int:
    return int(value.replace(",", ""))


def parse_order(text: str) -> Order:
    body = "\n".join(line.strip() for line in unicodedata.normalize("NFKC", text).splitlines())
    number = match_field(r"^【ご注文番号】 *([0-9]+)$", body, "ご注文番号")[1]
    order_date = match_field(r"^・ご注文日 *:? *([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日$", body, "ご注文日")
    ordered_on = date(*(int(value) for value in order_date.groups()))
    total_field = match_field(rf"^【ご注文金額】 *今回のお買い物合計金額 *{YEN}$", body, "合計金額")
    total = amount(total_field[1])
    products = match_field(r"^【ご注文商品】$", body, "ご注文商品")
    if total_field.end() >= products.start():
        raise YodobashiTxnError("合計金額とご注文商品の順序が不正です")

    products_text = re.split(r"^【", body[products.end():], maxsplit=1, flags=re.MULTILINE)[0]
    item_headers = list(re.finditer(r"^・「(.+)」$", products_text, re.MULTILINE))
    if not item_headers:
        raise YodobashiTxnError("商品明細が見つかりません")
    item_ends = [header.start() for header in item_headers[1:]] + [len(products_text)]
    items = []
    for header, end in zip(item_headers, item_ends):
        detail = match_field(
            rf"^合計 +([1-9][0-9]*) *点 +{YEN}$",
            products_text[header.end():end],
            "商品ごとの数量と金額",
        )
        items.append(Item(header[1], int(detail[1]), amount(detail[2])))
    shipping = 0
    if re.search(r"^・配達料金", products_text, re.MULTILINE):
        shipping = amount(match_field(rf"^・配達料金 *: *{YEN}$", products_text, "配達料金")[1])
    if sum(item.amount for item in items) + shipping != total:
        raise YodobashiTxnError("商品代金と配達料金の合計が注文金額と一致しません")

    payments: dict[str, int] = {}
    payment_text = body[total_field.end():products.start()]
    for line in re.findall(r"^・.*?でのお支払い.*$", payment_text, re.MULTILINE):
        payment = re.fullmatch(rf"・({CARD}|{POINTS})でのお支払い *:? *{YEN}", line)
        if payment is None:
            raise YodobashiTxnError("支払内訳に未対応の支払方法または金額があります")
        if payment[1] in payments:
            raise YodobashiTxnError("支払内訳の支払方法が重複しています")
        payments[payment[1]] = amount(payment[2])
    if not payments:
        method = match_field(r"^【お支払方法】 *(\S.*)$", body, "お支払方法")[1]
        if method not in {CARD, POINTS}:
            raise YodobashiTxnError("未対応の支払方法です")
        payments[method] = total
    if sum(payments.values()) != total:
        raise YodobashiTxnError("支払内訳の合計が注文金額と一致しません")

    return Order(number, ordered_on, tuple(items), shipping, payments.get(CARD, 0), payments.get(POINTS, 0))


def render_order(order: Order, expense_account: str, card_account: str, points_account: str) -> str:
    lines = [
        f"{order.ordered_on}  'ヨドバシドットコム",
        f"    ; ヨドバシ注文番号: {order.number}",
    ]
    for item in order.items:
        lines.append(f"    {expense_account}  {item.amount} JPY  ; {item.name} ×{item.quantity}")
    if order.shipping:
        lines.append(f"    {expense_account}  {order.shipping} JPY  ; 配達料金")
    if order.points_payment:
        lines.append(f"    {points_account}  -{order.points_payment} JPY  ; ゴールドポイント")
    if order.card_payment:
        lines.append(f"    {card_account}  -{order.card_payment} JPY")
    return "\n".join(lines) + "\n"


def account_arg(value: str) -> str:
    if not value or ";" in value or any(character.isspace() for character in value):
        raise argparse.ArgumentTypeError("空白やセミコロンを含まない勘定科目名を指定してください")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="*", type=Path, default=[Path(".tmp/gmail-yodobashi.com-export")],
                        help="EMLファイルまたは再帰走査するディレクトリ")
    parser.add_argument("--output-dir", type=Path, default=Path(".tmp"))
    parser.add_argument("--expense-account", type=account_arg, default="費用:未設定")
    parser.add_argument("--card-account", type=account_arg, default="資産:決済口座")
    parser.add_argument("--points-account", type=account_arg, default="費用:その他:ポイント割引")
    args = parser.parse_args(argv)

    orders: dict[str, tuple[Order, Path]] = {}
    duplicates = ignored = 0
    mail_parser = BytesParser(policy=policy.default)
    try:
        for path in find_eml_files(args.inputs):
            message = mail_parser.parsebytes(path.read_bytes())
            sender = parseaddr(str(message.get("From", "")))[1].lower()
            subject = unicodedata.normalize("NFKC", str(message.get("Subject", "")))
            if sender != SENDER or subject != SUBJECT:
                ignored += 1
                continue
            try:
                order = parse_order(extract_body(message))
            except (YodobashiTxnError, ValueError) as exc:
                raise YodobashiTxnError(f"{path}: {exc}") from exc
            previous = orders.get(order.number)
            if previous is not None:
                previous_order, previous_path = previous
                # 出荷倉庫などによる商品の並び替えでも同じ注文として扱う。
                if (
                    order.ordered_on != previous_order.ordered_on
                    or order.shipping != previous_order.shipping
                    or order.card_payment != previous_order.card_payment
                    or order.points_payment != previous_order.points_payment
                    or sorted(order.items) != sorted(previous_order.items)
                ):
                    raise YodobashiTxnError(f"注文番号が同じメールの明細が一致しません: {previous_path}, {path}")
                duplicates += 1
                continue
            orders[order.number] = order, path

        output = "-"
        if orders:
            stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
            destination = args.output_dir / f"Yodobashi-{stamp}.txn"
            sorted_orders = sorted((order for order, _ in orders.values()), key=lambda o: (o.ordered_on, o.number))
            write_new_file(destination, "\n".join(
                render_order(order, args.expense_account, args.card_account, args.points_account) for order in sorted_orders
            ))
            output = str(destination.resolve())
        print(f"SUMMARY transactions={len(orders)} duplicate_messages={duplicates} ignored_messages={ignored} output={output}")
    except (YodobashiTxnError, EmlBodyExportError, MatsuiTxnError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
