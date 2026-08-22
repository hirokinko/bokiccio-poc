#!/usr/bin/env python3
"""松井証券の投資信託取引成立EMLをTackler txn形式へ変換する。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser
from itertools import groupby
from pathlib import Path

from .paths import config_path
from typing import Iterable


DEFAULT_CONFIG_PATH = config_path("matsui_email_to_txn.json")
TARGET_SUBJECT = "【投資信託】取引成立のお知らせ"
TARGET_SENDER = "from@fund.matsui.co.jp"
TABLE_MARKER = "■取引成立銘柄"
TABLE_END = "約定単価は、1万口あたりの金額となります。"
TABLE_HEADERS = (
    "銘柄名",
    "売買",
    "口座区分",
    "決済区分",
    "約定単価",
    "取引数量",
    "受渡金額",
    "取引成立日",
    "受渡日",
)
INTEGER_YEN_RE = re.compile(r"^([0-9][0-9,]*)円$")
INTEGER_QUANTITY_RE = re.compile(r"^([0-9][0-9,]*)口$")


class MatsuiTxnError(RuntimeError):
    """設定、対象メール、または出力を安全に処理できない場合のエラー。"""


@dataclass(frozen=True)
class MatsuiSettings:
    transaction_name: str
    credit_account: str
    transaction_unit: str
    currency: str
    debit_accounts: dict[str, str]


@dataclass(frozen=True)
class MatsuiTrade:
    occurred_on: date
    fund_name: str
    debit_account: str
    quantity: int
    settlement_amount: int
    source: Path
    source_order: int


@dataclass(frozen=True)
class ReadResult:
    trades: list[MatsuiTrade]
    selected_messages: int
    ignored_messages: int
    duplicate_messages: int


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._hidden_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._hidden_depth:
            self._hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._hidden_depth:
            return
        text = _normalize_text(data)
        if text:
            self.parts.append(text)


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _nonempty_string(value: object, location: str, *, allow_spaces: bool = True) -> str:
    if not isinstance(value, str):
        raise MatsuiTxnError(f"{location} は空でない文字列で指定してください")
    stripped = value.strip()
    if not stripped:
        raise MatsuiTxnError(f"{location} は空でない文字列で指定してください")
    if "\n" in value or "\r" in value:
        raise MatsuiTxnError(f"{location} に改行は指定できません")
    if not allow_spaces and any(character.isspace() for character in stripped):
        raise MatsuiTxnError(f"{location} に空白は指定できません")
    return stripped


def load_settings(path: str | Path = DEFAULT_CONFIG_PATH) -> MatsuiSettings:
    config_path = Path(path)
    try:
        document = json.loads(config_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise MatsuiTxnError(f"設定はUTF-8で保存してください: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise MatsuiTxnError(
            f"設定JSONが不正です: {config_path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(document, dict):
        raise MatsuiTxnError(f"設定JSONのルートはオブジェクトで指定してください: {config_path}")
    if document.get("version") != 1:
        raise MatsuiTxnError(f"設定のversionは1を指定してください: {config_path}")

    raw_accounts = document.get("debit_accounts")
    if not isinstance(raw_accounts, dict) or not raw_accounts:
        raise MatsuiTxnError("debit_accounts は1件以上のオブジェクトで指定してください")
    debit_accounts: dict[str, str] = {}
    for raw_name, raw_account in raw_accounts.items():
        fund_name = _normalize_text(_nonempty_string(raw_name, "debit_accountsの銘柄名"))
        if fund_name in debit_accounts:
            raise MatsuiTxnError(f"正規化後に重複する銘柄名があります: {fund_name}")
        debit_accounts[fund_name] = _nonempty_string(
            raw_account, f"debit_accounts[{raw_name!r}]"
        )

    return MatsuiSettings(
        transaction_name=_nonempty_string(document.get("transaction_name"), "transaction_name"),
        credit_account=_nonempty_string(document.get("credit_account"), "credit_account"),
        transaction_unit=_nonempty_string(
            document.get("transaction_unit"), "transaction_unit", allow_spaces=False
        ),
        currency=_nonempty_string(document.get("currency"), "currency", allow_spaces=False),
        debit_accounts=debit_accounts,
    )


def find_eml_files(inputs: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for input_path in inputs:
        if not input_path.exists():
            raise MatsuiTxnError(f"入力が見つかりません: {input_path}")
        if input_path.is_file():
            if input_path.suffix.lower() != ".eml":
                raise MatsuiTxnError(f".emlファイルではありません: {input_path}")
            found.append(input_path)
        elif input_path.is_dir():
            found.extend(
                path
                for path in input_path.rglob("*")
                if path.is_file() and path.suffix.lower() == ".eml"
            )
        else:
            raise MatsuiTxnError(f"通常ファイルまたはディレクトリではありません: {input_path}")
    return sorted(set(path.resolve() for path in found))


def _is_target_message(message: EmailMessage) -> bool:
    sender = parseaddr(str(message.get("From", "")))[1].lower()
    return str(message.get("Subject", "")) == TARGET_SUBJECT and sender == TARGET_SENDER


def _message_html(message: EmailMessage, source: Path) -> str:
    body = message.get_body(preferencelist=("html",))
    if body is None or body.get_content_type() != "text/html":
        raise MatsuiTxnError(f"取引成立メールにHTML本文がありません: {source}")
    try:
        content = body.get_content()
    except (LookupError, UnicodeError) as exc:
        raise MatsuiTxnError(f"HTML本文をデコードできません: {source}") from exc
    if not isinstance(content, str):
        raise MatsuiTxnError(f"HTML本文を文字列として取得できません: {source}")
    return content


def _positive_integer(value: str, pattern: re.Pattern[str], field: str, source: Path) -> int:
    match = pattern.fullmatch(value)
    if not match:
        raise MatsuiTxnError(f"{field}を解釈できません: {source}: {value!r}")
    number = int(match.group(1).replace(",", ""))
    if number <= 0:
        raise MatsuiTxnError(f"{field}は正の整数である必要があります: {source}: {number}")
    return number


def parse_trade_html(html: str, source: Path, settings: MatsuiSettings) -> list[MatsuiTrade]:
    parser = _VisibleTextParser()
    parser.feed(html)
    try:
        marker_index = parser.parts.index(TABLE_MARKER)
    except ValueError as exc:
        raise MatsuiTxnError(f"取引成立銘柄の表がありません: {source}") from exc

    header_start = marker_index + 1
    actual_headers = tuple(parser.parts[header_start : header_start + len(TABLE_HEADERS)])
    if actual_headers != TABLE_HEADERS:
        raise MatsuiTxnError(f"取引成立銘柄の見出しが想定形式と異なります: {source}")
    data_start = header_start + len(TABLE_HEADERS)
    try:
        data_end = parser.parts.index(TABLE_END, data_start)
    except ValueError as exc:
        raise MatsuiTxnError(f"取引成立銘柄の表終端がありません: {source}") from exc
    cells = parser.parts[data_start:data_end]
    if not cells or len(cells) % len(TABLE_HEADERS):
        raise MatsuiTxnError(f"取引成立銘柄の項目数が想定形式と異なります: {source}")

    trades: list[MatsuiTrade] = []
    for source_order, offset in enumerate(range(0, len(cells), len(TABLE_HEADERS))):
        record = dict(zip(TABLE_HEADERS, cells[offset : offset + len(TABLE_HEADERS)]))
        if record["売買"] != "買":
            raise MatsuiTxnError(f"買付以外の取引には対応していません: {source}: {record['売買']!r}")
        if record["口座区分"] != "NISA":
            raise MatsuiTxnError(
                f"NISA以外の口座区分には対応していません: {source}: {record['口座区分']!r}"
            )
        if record["決済区分"] != "現金":
            raise MatsuiTxnError(
                f"現金以外の決済区分には対応していません: {source}: {record['決済区分']!r}"
            )
        fund_name = _normalize_text(record["銘柄名"])
        debit_account = settings.debit_accounts.get(fund_name)
        if debit_account is None:
            raise MatsuiTxnError(f"設定にない銘柄です: {source}: {fund_name!r}")
        quantity = _positive_integer(record["取引数量"], INTEGER_QUANTITY_RE, "取引数量", source)
        amount = _positive_integer(record["受渡金額"], INTEGER_YEN_RE, "受渡金額", source)
        if not INTEGER_YEN_RE.fullmatch(record["約定単価"]):
            raise MatsuiTxnError(f"約定単価を解釈できません: {source}: {record['約定単価']!r}")
        try:
            occurred_on = datetime.strptime(record["取引成立日"], "%Y/%m/%d").date()
            datetime.strptime(record["受渡日"], "%Y/%m/%d")
        except ValueError as exc:
            raise MatsuiTxnError(f"取引日を解釈できません: {source}: {exc}") from exc
        trades.append(
            MatsuiTrade(
                occurred_on=occurred_on,
                fund_name=fund_name,
                debit_account=debit_account,
                quantity=quantity,
                settlement_amount=amount,
                source=source,
                source_order=source_order,
            )
        )
    return trades


def read_trades(paths: Iterable[Path], settings: MatsuiSettings) -> ReadResult:
    trades: list[MatsuiTrade] = []
    selected = ignored = duplicates = 0
    seen_messages: set[str] = set()
    parser = BytesParser(policy=policy.default)
    for path in paths:
        try:
            raw_message = path.read_bytes()
            message = parser.parsebytes(raw_message)
        except (OSError, ValueError) as exc:
            raise MatsuiTxnError(f"EMLを読み込めません: {path}: {exc}") from exc
        if not _is_target_message(message):
            ignored += 1
            continue
        identity = str(message.get("Message-ID", "")).strip() or hashlib.sha256(raw_message).hexdigest()
        if identity in seen_messages:
            duplicates += 1
            continue
        seen_messages.add(identity)
        selected += 1
        trades.extend(parse_trade_html(_message_html(message, path), path, settings))

    trades.sort(key=lambda trade: (trade.occurred_on, str(trade.source), trade.source_order))
    return ReadResult(trades, selected, ignored, duplicates)


def render_transactions(trades: Iterable[MatsuiTrade], settings: MatsuiSettings) -> str:
    ordered = sorted(trades, key=lambda trade: (trade.occurred_on, str(trade.source), trade.source_order))
    blocks: list[str] = []
    for occurred_on, daily_trades in groupby(ordered, key=lambda trade: trade.occurred_on):
        lines = [f"{occurred_on.isoformat()}  '{settings.transaction_name}"]
        for trade in daily_trades:
            lines.append(
                f"    {trade.debit_account}  {trade.quantity} {settings.transaction_unit} "
                f"= {trade.settlement_amount} {settings.currency}"
            )
        lines.append(f"    {settings.credit_account}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def output_path(output_dir: Path, executed_at: datetime) -> Path:
    return output_dir / f"Matsui-{executed_at.strftime('%Y%m%d-%H%M%S')}.txn"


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
            raise MatsuiTxnError(f"出力ファイルが既に存在します: {path}") from exc
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        default=[Path(".tmp/gmail-matsui-export")],
        help="EMLファイルまたは再帰走査するディレクトリ（既定: .tmp/gmail-matsui-export）",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="勘定・単位設定JSON")
    parser.add_argument("--output-dir", type=Path, default=Path(".tmp"), help="出力先（既定: .tmp）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(args.config)
        paths = find_eml_files(args.inputs)
        result = read_trades(paths, settings)
        if not result.trades:
            raise MatsuiTxnError("松井証券の投資信託買付が見つかりません")
        destination = output_path(args.output_dir, datetime.now().astimezone())
        write_new_file(destination, render_transactions(result.trades, settings))
        transaction_count = len({trade.occurred_on for trade in result.trades})
        print(
            f"SUMMARY transactions={transaction_count} postings={len(result.trades)} "
            f"selected_messages={result.selected_messages} ignored_messages={result.ignored_messages} "
            f"duplicate_messages={result.duplicate_messages} output={destination}"
        )
        return 0
    except (MatsuiTxnError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
