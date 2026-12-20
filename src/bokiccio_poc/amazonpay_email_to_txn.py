#!/usr/bin/env python3
"""Amazon Payの請求通知EMLをTackler txn形式へ変換する。"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path

from .eml_body_export import EmlBodyExportError, extract_body, find_eml_files
from .matsui_email_to_txn import MatsuiTxnError, write_new_file


SENDER = "no-reply@amazon.com"
SUBJECT_SUFFIX = ": Amazon Pay ご請求内容のお知らせ"
YEN = r"¥ *([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
DEFAULT_EXPENSE_ACCOUNT = "費用:未設定"
DEFAULT_PAYMENT_ACCOUNT = "負債:クレジットカード"


class AmazonPayTxnError(RuntimeError):
    """請求通知の形式や値に矛盾があり変換できない場合のエラー。"""


@dataclass(frozen=True)
class Charge:
    order_number: str
    merchant: str
    processed_at: datetime
    amount: int
    payment_method: str


@dataclass(frozen=True)
class Settings:
    default_expense_account: str
    default_payment_account: str
    merchant_rules: dict[str, tuple[str, str]]
    payment_accounts: dict[str, str]


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def payment_key(value: str) -> str:
    card = re.fullmatch(r"([A-Za-z][A-Za-z ]*?) *\*{2,} *([0-9]{4})", normalize(value))
    if card is None:
        raise AmazonPayTxnError("お支払い方法の形式が不正です")
    return f"{card[1].strip().lower()} **{card[2]}"


def summary_field(summary: str, label: str) -> str:
    matches = re.findall(rf"^{re.escape(label)}\s+([^\n]+)$", summary, re.MULTILINE)
    if len(matches) != 1:
        raise AmazonPayTxnError(f"{label}を1件取得できません")
    return matches[0]


def parse_charge(text: str, merchant: str) -> Charge:
    body = "\n".join(normalize(line) for line in text.splitlines())
    summary = re.split(r"^お取引の概要$", body, flags=re.MULTILINE)
    if len(summary) != 2:
        raise AmazonPayTxnError("お取引の概要を1件取得できません")
    completion = re.findall(
        rf"^{re.escape(merchant)} *にて *{YEN} *のお支払いが完了しました。",
        summary[0], re.MULTILINE,
    )
    total = re.fullmatch(YEN, summary_field(summary[1], "ご請求金額"))
    if total is None or len(completion) != 1:
        raise AmazonPayTxnError("お支払い完了またはご請求金額の形式が不正です")
    amount = int(total[1].replace(",", ""))
    if amount <= 0 or amount != int(completion[0].replace(",", "")):
        raise AmazonPayTxnError("お支払い完了の金額とご請求金額が一致しません")

    order = summary_field(summary[1], "Amazon Pay注文番号")
    if re.fullmatch(r"P[0-9]{2}-[0-9]{7}-[0-9]{7}", order) is None:
        raise AmazonPayTxnError("Amazon Pay注文番号の形式が不正です")
    payment_method = payment_key(summary_field(summary[1], "お支払い方法"))

    raw_date = summary_field(summary[1], "処理日")
    processed = re.fullmatch(r"([0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日)(?:[月火水木金土日]曜日)? +([0-9]{1,2}:[0-9]{2}:[0-9]{2}) JST", raw_date)
    if processed is None:
        raise AmazonPayTxnError("JSTの処理日の形式が不正です")
    processed_at = datetime.strptime(f"{processed[1]} {processed[2]}", "%Y年%m月%d日 %H:%M:%S")
    return Charge(order, merchant, processed_at, amount, payment_method)


def account_arg(value: str) -> str:
    if not isinstance(value, str) or not value or ";" in value or any(character.isspace() for character in value):
        raise argparse.ArgumentTypeError("空白やセミコロンを含まない勘定科目名を指定してください")
    return value


def load_settings(path: Path | None) -> Settings:
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path else {}
        if not isinstance(document, dict):
            raise AmazonPayTxnError("設定はJSONオブジェクトで指定してください")
        default_expense = account_arg(document.get("default_expense_account", DEFAULT_EXPENSE_ACCOUNT))
        default_payment = account_arg(document.get("default_payment_account", DEFAULT_PAYMENT_ACCOUNT))
        raw_merchants = document.get("merchant_rules", {})
        raw_payments = document.get("payment_accounts", {})
        if not isinstance(raw_merchants, dict) or not isinstance(raw_payments, dict):
            raise AmazonPayTxnError("merchant_rules と payment_accounts はオブジェクトで指定してください")

        merchant_rules = {}
        for merchant, rule in raw_merchants.items():
            key = normalize(merchant)
            if not isinstance(rule, dict) or not key or key in merchant_rules:
                raise AmazonPayTxnError(f"merchant_rules の販売事業者または規則が不正です: {merchant!r}")
            name = rule.get("transaction_name", key)
            if not isinstance(name, str) or not name.strip() or any(c in name for c in "\r\n;"):
                raise AmazonPayTxnError("transaction_name は改行やセミコロンを含まない文字列で指定してください")
            merchant_rules[key] = name.strip(), account_arg(rule.get("expense_account", default_expense))

        payment_accounts = {}
        for payment, account in raw_payments.items():
            key = payment_key(payment)
            if key in payment_accounts:
                raise AmazonPayTxnError("payment_accounts に同じカードが複数登録されています")
            payment_accounts[key] = account_arg(account)
        return Settings(default_expense, default_payment, merchant_rules, payment_accounts)
    except (OSError, ValueError, argparse.ArgumentTypeError, AmazonPayTxnError) as exc:
        raise AmazonPayTxnError(f"設定を読み込めません: {path}: {exc}") from exc


def render_charge(
    charge: Charge, settings: Settings, expense_account: str | None, payment_account: str | None,
) -> str:
    name, default_expense = settings.merchant_rules.get(
        charge.merchant, (charge.merchant, settings.default_expense_account),
    )
    card_account = payment_account or settings.payment_accounts.get(
        charge.payment_method, settings.default_payment_account,
    )
    return (
        f"{charge.processed_at.date()}  '{name}\n"
        f"    ; Amazon Pay注文番号: {charge.order_number}\n"
        f"    {expense_account or default_expense}  {charge.amount} JPY\n"
        f"    {card_account}  -{charge.amount} JPY\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="*", type=Path, default=[Path(".tmp/gmail-amazonpay-export")],
                        help="EMLファイルまたは再帰走査するディレクトリ")
    parser.add_argument("--output-dir", type=Path, default=Path(".tmp"))
    parser.add_argument("--config", type=Path, help="販売事業者・カード別の勘定設定JSON")
    parser.add_argument("--expense-account", type=account_arg)
    parser.add_argument("--payment-account", type=account_arg)
    args = parser.parse_args(argv)

    charges: dict[str, tuple[Charge, Path]] = {}
    duplicates = ignored = 0
    mail_parser = BytesParser(policy=policy.default)
    try:
        settings = load_settings(args.config)
        for path in find_eml_files(args.inputs):
            message = mail_parser.parsebytes(path.read_bytes())
            sender = parseaddr(str(message.get("From", "")))[1].lower()
            subject = normalize(str(message.get("Subject", "")))
            if sender != SENDER or not subject.endswith(SUBJECT_SUFFIX):
                ignored += 1
                continue
            merchant = subject.removesuffix(SUBJECT_SUFFIX).strip()
            if not merchant or ";" in merchant:
                raise AmazonPayTxnError(f"件名の販売事業者名が不正です: {path}")
            try:
                charge = parse_charge(extract_body(message), merchant)
            except (AmazonPayTxnError, ValueError) as exc:
                raise AmazonPayTxnError(f"{path}: {exc}") from exc
            previous = charges.get(charge.order_number)
            if previous is not None:
                previous_charge, previous_path = previous
                if charge != previous_charge:
                    raise AmazonPayTxnError(f"注文番号が同じメールの請求内容が一致しません: {previous_path}, {path}")
                duplicates += 1
                continue
            charges[charge.order_number] = charge, path

        output = "-"
        if charges:
            sorted_charges = sorted(
                (charge for charge, _ in charges.values()),
                key=lambda charge: (charge.processed_at, charge.order_number),
            )
            content = "\n".join(
                render_charge(charge, settings, args.expense_account, args.payment_account)
                for charge in sorted_charges
            )
            stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
            destination = args.output_dir / f"AmazonPay-{stamp}.txn"
            write_new_file(destination, content)
            output = str(destination.resolve())
        print(f"SUMMARY transactions={len(charges)} duplicate_messages={duplicates} ignored_messages={ignored} output={output}")
    except (AmazonPayTxnError, EmlBodyExportError, MatsuiTxnError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
