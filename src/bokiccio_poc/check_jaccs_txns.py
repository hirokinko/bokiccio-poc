#!/usr/bin/env python3
"""JACCSカードCSVの各明細が帳簿へ入力済みか確認する。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .jaccs_common import (
    JaccsFormatError,
    load_merchant_rules,
    match_entries,
    read_ledger_entries,
    read_statement_data,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="JACCSから取得したCSV（CP932またはUTF-8）")
    parser.add_argument(
        "--ledger",
        type=Path,
        action="append",
        default=None,
        help="帳簿ファイルまたはディレクトリ。複数指定可（既定: txns）",
    )
    parser.add_argument(
        "--date-window",
        type=int,
        default=14,
        metavar="DAYS",
        help="利用日と帳簿日付の許容差（既定: 14日）",
    )
    parser.add_argument("--rules", type=Path, help="加盟店分類ルールJSON（既定: config/jaccs_merchants.json）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.date_window < 0:
        print("error: --date-window は0以上で指定してください", file=sys.stderr)
        return 2
    try:
        rules = load_merchant_rules(args.rules)
        statement_data = read_statement_data(args.csv)
        statement = list(statement_data.entries)
        ledger = read_ledger_entries(args.ledger or [Path("txns")])
        result = match_entries(statement, ledger, date_window=args.date_window, rules=rules)
    except (JaccsFormatError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    for entry in result.missing:
        print(
            f"MISSING {entry.used_on.isoformat()} | {entry.merchant} | "
            f"{entry.amount:,} JPY | CSV line {entry.line_number}"
        )
    for payment in statement_data.planned_payments:
        print(
            f"PLANNED {payment.due_on.isoformat()} | JACCSカード引落予定 | "
            f"{payment.amount:,} JPY | CSV line {payment.line_number}"
        )
    missing_total = sum(entry.amount for entry in result.missing)
    planned_total = sum(payment.amount for payment in statement_data.planned_payments)
    print(
        f"SUMMARY total={len(statement)} matched={len(result.matched)} "
        f"missing={len(result.missing)} missing_amount={missing_total:,} JPY "
        f"planned={len(statement_data.planned_payments)} "
        f"planned_amount={planned_total:,} JPY"
    )
    return 1 if result.missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
