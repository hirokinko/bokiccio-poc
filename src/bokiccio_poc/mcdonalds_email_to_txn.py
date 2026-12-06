#!/usr/bin/env python3
"""マクドナルドのモバイルオーダー確認EMLをTackler txn形式へ変換する。"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path

from . import eml_body_export, matsui_email_to_txn as import_state
from .eml_common import message_identity


TARGET_SENDER = "noreply@nsp.mdj.jp"
TARGET_SUBJECT = "【モバイルオーダー】ご注文ありがとうございます"
DEFAULT_EXPENSE_ACCOUNT = "費用:食費:外食"
DEFAULT_PAYMENT_ACCOUNT = "資産:決済口座"
YEN_PATTERN = r"[¥￥]([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
ITEM_PATTERN = re.compile(rf"^([1-9][0-9]*)\n(?:[＊*]\n)?([^\n]+)\n{YEN_PATTERN}$", re.MULTILINE)


class McDonaldsTxnError(RuntimeError):
    """注文メールの形式または金額が想定と異なる場合のエラー。"""


@dataclass(frozen=True)
class Item:
    name: str
    quantity: int
    amount: int


@dataclass(frozen=True)
class Receipt:
    ordered_at: datetime
    store: str
    items: tuple[Item, ...]
    taxes: tuple[tuple[int, int], ...]
    charged: int


def field(body: str, label: str) -> str:
    matches = re.findall(rf"^{re.escape(label)}(?: ?[：:])?\n([^\n]+)$", body, re.MULTILINE)
    if len(matches) != 1:
        raise McDonaldsTxnError(f"{label} を1件取得できません")
    return matches[0]


def yen(value: str) -> int:
    match = re.fullmatch(YEN_PATTERN, value)
    if match is None:
        raise McDonaldsTxnError("円金額の形式が不正です")
    return int(match[1].replace(",", ""))


def parse_receipt(message: EmailMessage) -> Receipt:
    part = message.get_body(preferencelist=("html", "plain"))
    if part is None:
        raise McDonaldsTxnError("注文メールの本文がありません")
    receipt_text = eml_body_export.extract_body(part)
    body = "\n".join(" ".join(line.split()) for line in receipt_text.splitlines() if line.strip())
    try:
        ordered_at = datetime.strptime(field(body, "ご注文日時"), "%Y/%m/%d %H:%M:%S")
    except ValueError as exc:
        raise McDonaldsTxnError("ご注文日時の形式が不正です") from exc
    store = field(body, "店舗名")
    if ";" in store:
        raise McDonaldsTxnError("店舗名にセミコロンが含まれています")

    items_section = re.search(r"^数量\n品目\n価格\n(.+?)\n合計$", body, re.MULTILINE | re.DOTALL)
    if items_section is None:
        raise McDonaldsTxnError("注文明細の範囲を取得できません")
    items = tuple(
        Item(name, int(quantity), int(amount.replace(",", "")))
        for quantity, name, amount in ITEM_PATTERN.findall(items_section[1])
    )
    total = yen(field(body, "合計"))
    charged = yen(field(body, "ご請求金額"))
    if not items or charged <= 0 or sum(item.amount for item in items) != total or total != charged:
        raise McDonaldsTxnError("注文明細、合計、ご請求金額が一致しません")

    tax_bases = 0
    taxes: list[tuple[int, int]] = []
    lines = body.splitlines()
    for rate in (10, 8):
        label = f"{rate}%対象"
        if label not in lines:
            continue
        base = yen(field(body, label))
        tax_row = re.findall(rf"^{label}\n[^\n]+\n[（(]内消費税\n([^\n]+)[）)]$", body, re.MULTILINE)
        if len(tax_row) != 1:
            raise McDonaldsTxnError(f"{rate}%の内消費税を1件取得できません")
        tax = yen(tax_row[0])
        if tax > base:
            raise McDonaldsTxnError(f"{rate}%の内消費税が対象額を超えています")
        tax_bases += base
        if tax:
            taxes.append((rate, tax))
    if tax_bases != total:
        raise McDonaldsTxnError("税率別対象額と合計が一致しません")
    return Receipt(ordered_at, store, items, tuple(taxes), charged)


def render_transaction(receipt: Receipt, expense_account: str, payment_account: str) -> str:
    lines = [f"{receipt.ordered_at.date()}  'マクドナルド {receipt.store}"]
    for item in receipt.items:
        description = f"{item.name} ×{item.quantity}" if item.quantity > 1 else item.name
        lines.append(f"    {expense_account}  {item.amount} JPY    ; {description}")
    for rate, tax in receipt.taxes:
        lines.append(f"    費用:税金:消費税:税率{rate}％  {tax} JPY")
    if receipt.taxes:
        lines.append(f"    費用:その他:内税  -{sum(tax for _, tax in receipt.taxes)} JPY")
    lines.append(f"    {payment_account}  -{receipt.charged} JPY")
    return "\n".join(lines) + "\n"


def account_arg(value: str) -> str:
    if not value or ";" in value or any(character.isspace() for character in value):
        raise argparse.ArgumentTypeError("空白やセミコロンを含まない勘定科目名を指定してください")
    return value


def run(args: argparse.Namespace, state_path: Path) -> None:
    state = import_state.load_import_state(state_path)
    import_state.recover_pending(state, state_path)
    receipts: dict[str, Receipt] = {}
    skipped = ignored = 0
    parser = BytesParser(policy=policy.default)
    for path in eml_body_export.find_eml_files(args.inputs):
        try:
            raw = path.read_bytes()
            message = parser.parsebytes(raw)
            sender = parseaddr(str(message.get("From", "")))[1].lower()
            if sender != TARGET_SENDER or str(message.get("Subject", "")) != TARGET_SUBJECT:
                ignored += 1
                continue
            identity = message_identity(message, raw)
            if identity in state["processed"] or identity in receipts:
                skipped += 1
                continue
            receipts[identity] = parse_receipt(message)
        except (McDonaldsTxnError, ValueError) as exc:
            raise McDonaldsTxnError(f"{path}: {exc}") from exc

    destination = "-"
    if receipts:
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        output = (args.output_dir / f"McDonalds-{stamp}.txn").resolve()
        content = "\n".join(
            render_transaction(receipt, args.expense_account, args.payment_account)
            for receipt in sorted(receipts.values(), key=lambda receipt: receipt.ordered_at)
        )
        import_state.commit_import(state, state_path, output, content, receipts)
        destination = str(output)
    print(f"SUMMARY transactions={len(receipts)} skipped={skipped} ignored={ignored} output={destination}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="*", type=Path, default=[Path(".tmp/gmail-mcdonalds-export")],
                        help="EMLファイルまたは再帰走査するディレクトリ")
    parser.add_argument("--output-dir", type=Path, default=Path(".tmp"), help="txnの出力先")
    parser.add_argument("--state", type=Path, help="取り込み済み状態ファイル")
    parser.add_argument("--expense-account", type=account_arg, default=DEFAULT_EXPENSE_ACCOUNT)
    parser.add_argument("--payment-account", type=account_arg, default=DEFAULT_PAYMENT_ACCOUNT)
    args = parser.parse_args(argv)
    state_path = args.state or args.output_dir / ".mcdonalds-email-to-txn-state.json"
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    try:
        with import_state.exclusive_state_lock(lock_path):
            run(args, state_path)
    except (McDonaldsTxnError, eml_body_export.EmlBodyExportError, import_state.MatsuiTxnError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
