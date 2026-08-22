#!/usr/bin/env python3
"""Oliveデビット利用通知の本文をTackler txn形式へ変換する。"""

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
from pathlib import Path

from .paths import config_path
from typing import Iterable


DEFAULT_CONFIG_PATH = config_path("olive_accounts.json")
OLIVE_MARKER = "OLIVEフレキシブルペイ"
DEBIT_MODE_MARKER = "デビットモード"
FIELD_RE = re.compile(r"^◇(利用日|利用先|利用金額|承認番号)\s*:\s*(.*?)\s*$")
AMOUNT_RE = re.compile(r"^([0-9][0-9,]*)円$")


class OliveTxnError(RuntimeError):
    """Olive通知、設定、または出力を安全に処理できない場合のエラー。"""


@dataclass(frozen=True)
class OliveAccounts:
    debit_account: str
    credit_account: str


@dataclass(frozen=True, order=True)
class OlivePayment:
    used_at: datetime
    amount: int
    approval_number: str
    merchant: str
    source: Path

    @property
    def duplicate_key(self) -> tuple[datetime, int, str]:
        return self.used_at, self.amount, self.approval_number


def _nonempty_string(value: object, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OliveTxnError(f"{location} は空でない文字列で指定してください")
    normalized = value.strip()
    if "\n" in normalized or "\r" in normalized:
        raise OliveTxnError(f"{location} に改行は指定できません")
    return normalized


def load_accounts(path: str | Path = DEFAULT_CONFIG_PATH) -> OliveAccounts:
    config_path = Path(path)
    try:
        document = json.loads(config_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise OliveTxnError(f"設定はUTF-8で保存してください: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise OliveTxnError(
            f"設定JSONが不正です: {config_path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(document, dict):
        raise OliveTxnError(f"設定JSONのルートはオブジェクトで指定してください: {config_path}")
    if document.get("version") != 1:
        raise OliveTxnError(f"設定のversionは1を指定してください: {config_path}")
    return OliveAccounts(
        debit_account=_nonempty_string(document.get("debit_account"), "debit_account"),
        credit_account=_nonempty_string(document.get("credit_account"), "credit_account"),
    )


def find_text_files(inputs: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for input_path in inputs:
        if not input_path.exists():
            raise OliveTxnError(f"入力が見つかりません: {input_path}")
        if input_path.is_file():
            if input_path.suffix.lower() != ".txt":
                raise OliveTxnError(f".txtファイルではありません: {input_path}")
            found.append(input_path)
        elif input_path.is_dir():
            found.extend(
                path
                for path in input_path.rglob("*")
                if path.is_file() and path.suffix.lower() == ".txt"
            )
        else:
            raise OliveTxnError(f"通常ファイルまたはディレクトリではありません: {input_path}")
    return sorted(set(path.resolve() for path in found))


def _normalized_text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).replace("\r\n", "\n").replace("\r", "\n")


def _payment_from_fields(fields: dict[str, str], source: Path) -> OlivePayment:
    required = ("利用日", "利用先", "利用金額", "承認番号")
    missing = [name for name in required if not fields.get(name)]
    if missing:
        raise OliveTxnError(f"Oliveデビット通知の項目が不足しています: {source}: {', '.join(missing)}")
    try:
        used_at = datetime.strptime(fields["利用日"], "%Y/%m/%d %H:%M:%S")
    except ValueError as exc:
        raise OliveTxnError(f"利用日時を解釈できません: {source}: {fields['利用日']!r}") from exc
    amount_match = AMOUNT_RE.fullmatch(fields["利用金額"])
    if not amount_match:
        raise OliveTxnError(f"利用金額を解釈できません: {source}: {fields['利用金額']!r}")
    amount = int(amount_match.group(1).replace(",", ""))
    if amount <= 0:
        raise OliveTxnError(f"利用金額は正の整数である必要があります: {source}: {amount}")
    approval_number = fields["承認番号"]
    if not approval_number.isdigit():
        raise OliveTxnError(f"承認番号を解釈できません: {source}: {approval_number!r}")
    return OlivePayment(
        used_at=used_at,
        amount=amount,
        approval_number=approval_number,
        merchant=_nonempty_string(fields["利用先"], f"{source}:利用先"),
        source=source,
    )


def parse_olive_debit_text(text: str, source: Path) -> list[OlivePayment]:
    normalized = _normalized_text(text)
    searchable = normalized.upper()
    if OLIVE_MARKER not in searchable or DEBIT_MODE_MARKER not in searchable:
        return []

    payments: list[OlivePayment] = []
    fields: dict[str, str] = {}
    for raw_line in normalized.splitlines():
        match = FIELD_RE.fullmatch(raw_line.strip())
        if not match:
            continue
        name, value = match.groups()
        if name == "利用日" and fields:
            payments.append(_payment_from_fields(fields, source))
            fields = {}
        fields[name] = value.strip()
    if fields:
        payments.append(_payment_from_fields(fields, source))
    if not payments:
        raise OliveTxnError(f"Oliveデビット通知に利用明細がありません: {source}")
    return payments


def read_payments(paths: Iterable[Path]) -> tuple[list[OlivePayment], int]:
    payments: list[OlivePayment] = []
    ignored = 0
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise OliveTxnError(f"メール本文はUTF-8で保存してください: {path}") from exc
        parsed = parse_olive_debit_text(text, path)
        if parsed:
            payments.extend(parsed)
        else:
            ignored += 1

    unique: dict[tuple[datetime, int, str], OlivePayment] = {}
    for payment in payments:
        unique.setdefault(payment.duplicate_key, payment)
    return sorted(unique.values()), ignored


def render_transactions(payments: Iterable[OlivePayment], accounts: OliveAccounts) -> str:
    blocks = []
    for payment in payments:
        blocks.append(
            "\n".join(
                (
                    f"{payment.used_at.date().isoformat()}  '{payment.merchant}",
                    f"    {accounts.debit_account}  {payment.amount} JPY",
                    f"    {accounts.credit_account}",
                )
            )
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def output_path(output_dir: Path, executed_at: datetime) -> Path:
    return output_dir / f"Olive-{executed_at.strftime('%Y%m%d-%H%M%S')}.txn"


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
            raise OliveTxnError(f"出力ファイルが既に存在します: {path}") from exc
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs", nargs="*", type=Path, default=[Path(".tmp")],
        help="抽出済みメール本文または再帰走査するディレクトリ（既定: .tmp）",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="勘定科目設定JSON")
    parser.add_argument("--output-dir", type=Path, default=Path(".tmp"), help="出力先（既定: .tmp）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        accounts = load_accounts(args.config)
        paths = find_text_files(args.inputs)
        payments, ignored = read_payments(paths)
        if not payments:
            raise OliveTxnError("Oliveデビットの支払いが見つかりません")
        destination = output_path(args.output_dir, datetime.now().astimezone())
        write_new_file(destination, render_transactions(payments, accounts))
        print(f"SUMMARY transactions={len(payments)} ignored_files={ignored} output={destination}")
        return 0
    except (OliveTxnError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
