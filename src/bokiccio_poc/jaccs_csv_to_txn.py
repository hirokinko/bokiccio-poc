#!/usr/bin/env python3
"""JACCSカードCSVをTackler形式の取引へ変換する。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .jaccs_common import JaccsFormatError, load_merchant_rules, read_statement, render_transactions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="JACCSから取得したCSV（CP932またはUTF-8）")
    parser.add_argument("-o", "--output", type=Path, help="出力先。省略時は標準出力")
    parser.add_argument("--rules", type=Path, help="加盟店分類ルールJSON（既定: config/jaccs_merchants.json）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rules = load_merchant_rules(args.rules)
        output = render_transactions(read_statement(args.csv), rules)
        if args.output:
            args.output.write_text(output, encoding="utf-8")
        else:
            sys.stdout.write(output)
    except (JaccsFormatError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
