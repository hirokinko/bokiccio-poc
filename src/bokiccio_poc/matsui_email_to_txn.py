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
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser
from itertools import groupby
from pathlib import Path
from typing import Any, Iterable

from .eml_common import message_identity
from .paths import config_path


DEFAULT_CONFIG_PATH = config_path("matsui_email_to_txn.json")
STATE_VERSION = 1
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
    debit_accounts: dict[tuple[str, str, str], str]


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
    processed_messages: int
    selected_identities: tuple[str, ...]


@dataclass(frozen=True)
class IdentityScanResult:
    identities: tuple[str, ...]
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
    debit_accounts: dict[tuple[str, str, str], str] = {}
    for raw_name, raw_account in raw_accounts.items():
        fund_name = _normalize_text(_nonempty_string(raw_name, "debit_accountsの銘柄名"))
        key = ("NISA", "現金", fund_name)
        if key in debit_accounts:
            raise MatsuiTxnError(f"正規化後に重複する取引条件があります: {key}")
        debit_accounts[key] = _nonempty_string(
            raw_account, f"debit_accounts[{raw_name!r}]"
        )

    raw_additional_accounts = document.get("additional_debit_accounts", [])
    if not isinstance(raw_additional_accounts, list):
        raise MatsuiTxnError("additional_debit_accounts は配列で指定してください")
    for index, raw_rule in enumerate(raw_additional_accounts):
        location = f"additional_debit_accounts[{index}]"
        if not isinstance(raw_rule, dict):
            raise MatsuiTxnError(f"{location} はオブジェクトで指定してください")
        account_type = _normalize_text(
            _nonempty_string(raw_rule.get("account_type"), f"{location}.account_type")
        )
        settlement_type = _normalize_text(
            _nonempty_string(raw_rule.get("settlement_type"), f"{location}.settlement_type")
        )
        fund_name = _normalize_text(
            _nonempty_string(raw_rule.get("fund_name"), f"{location}.fund_name")
        )
        key = (account_type, settlement_type, fund_name)
        if key in debit_accounts:
            raise MatsuiTxnError(f"正規化後に重複する取引条件があります: {key}")
        debit_accounts[key] = _nonempty_string(
            raw_rule.get("debit_account"), f"{location}.debit_account"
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


def _read_message(path: Path, parser: BytesParser) -> tuple[bytes, EmailMessage]:
    try:
        raw_message = path.read_bytes()
        return raw_message, parser.parsebytes(raw_message)
    except (OSError, ValueError) as exc:
        raise MatsuiTxnError(f"EMLを読み込めません: {path}: {exc}") from exc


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
        fund_name = _normalize_text(record["銘柄名"])
        account_type = _normalize_text(record["口座区分"])
        settlement_type = _normalize_text(record["決済区分"])
        debit_account = settings.debit_accounts.get(
            (account_type, settlement_type, fund_name)
        )
        if debit_account is None:
            raise MatsuiTxnError(
                f"設定にない銘柄または取引条件です: {source}: "
                f"口座区分={account_type!r}, 決済区分={settlement_type!r}, "
                f"銘柄={fund_name!r}"
            )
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


def read_trades(
    paths: Iterable[Path],
    settings: MatsuiSettings,
    processed_identities: set[str] | None = None,
) -> ReadResult:
    trades: list[MatsuiTrade] = []
    selected = ignored = duplicates = processed = 0
    seen_messages: set[str] = set()
    selected_identities: list[str] = []
    already_processed = processed_identities or set()
    parser = BytesParser(policy=policy.default)
    for path in paths:
        raw_message, message = _read_message(path, parser)
        if not _is_target_message(message):
            ignored += 1
            continue
        identity = message_identity(message, raw_message)
        if identity in already_processed:
            processed += 1
            continue
        if identity in seen_messages:
            duplicates += 1
            continue
        seen_messages.add(identity)
        selected_identities.append(identity)
        selected += 1
        trades.extend(parse_trade_html(_message_html(message, path), path, settings))

    trades.sort(key=lambda trade: (trade.occurred_on, str(trade.source), trade.source_order))
    return ReadResult(
        trades,
        selected,
        ignored,
        duplicates,
        processed,
        tuple(selected_identities),
    )


def scan_target_identities(paths: Iterable[Path]) -> IdentityScanResult:
    identities: list[str] = []
    seen: set[str] = set()
    ignored = duplicates = 0
    parser = BytesParser(policy=policy.default)
    for path in paths:
        raw_message, message = _read_message(path, parser)
        if not _is_target_message(message):
            ignored += 1
            continue
        identity = message_identity(message, raw_message)
        if identity in seen:
            duplicates += 1
            continue
        seen.add(identity)
        identities.append(identity)
    return IdentityScanResult(tuple(identities), ignored, duplicates)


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


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _new_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "processed": {}, "pending": None}


def _validate_state(document: Any, path: Path) -> dict[str, Any]:
    if not isinstance(document, dict) or set(document) != {"version", "processed", "pending"}:
        raise MatsuiTxnError(f"状態ファイルの形式が不正です: {path}")
    if document["version"] != STATE_VERSION:
        raise MatsuiTxnError(
            f"状態ファイルのversionが不正です: {path}: {document['version']!r}"
        )
    processed = document["processed"]
    if not isinstance(processed, dict):
        raise MatsuiTxnError(f"状態ファイルのprocessedが不正です: {path}")
    for identity, record in processed.items():
        if not isinstance(identity, str) or not identity:
            raise MatsuiTxnError(f"状態ファイルのメール識別子が不正です: {path}")
        if not isinstance(record, dict) or set(record) != {"output", "processed_at"}:
            raise MatsuiTxnError(f"状態ファイルの完了記録が不正です: {path}: {identity!r}")
        if record["output"] is not None and not isinstance(record["output"], str):
            raise MatsuiTxnError(f"状態ファイルのoutputが不正です: {path}: {identity!r}")
        if not isinstance(record["processed_at"], str) or not record["processed_at"]:
            raise MatsuiTxnError(f"状態ファイルのprocessed_atが不正です: {path}: {identity!r}")

    pending = document["pending"]
    if pending is not None:
        expected_keys = {"identities", "output", "content", "content_sha256", "created_at"}
        if not isinstance(pending, dict) or set(pending) != expected_keys:
            raise MatsuiTxnError(f"状態ファイルのpendingが不正です: {path}")
        identities = pending["identities"]
        if (
            not isinstance(identities, list)
            or not identities
            or any(not isinstance(identity, str) or not identity for identity in identities)
            or len(identities) != len(set(identities))
        ):
            raise MatsuiTxnError(f"状態ファイルのpending.identitiesが不正です: {path}")
        for field in ("output", "content", "content_sha256", "created_at"):
            if not isinstance(pending[field], str) or not pending[field]:
                raise MatsuiTxnError(f"状態ファイルのpending.{field}が不正です: {path}")
        actual_digest = hashlib.sha256(pending["content"].encode("utf-8")).hexdigest()
        if pending["content_sha256"] != actual_digest:
            raise MatsuiTxnError(f"状態ファイルのpending本文ハッシュが一致しません: {path}")
    return document


def load_import_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _new_state()
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MatsuiTxnError(f"状態ファイルを読み込めません: {path}: {exc}") from exc
    return _validate_state(document, path)


def save_import_state(path: Path, state: dict[str, Any]) -> None:
    _validate_state(state, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    data = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
            temporary_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


@contextmanager
def exclusive_state_lock(path: Path):
    try:
        import fcntl
    except ImportError as exc:
        raise MatsuiTxnError("排他ロックにはfcntlを利用できるUnix環境が必要です") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MatsuiTxnError(f"同じ状態を使う変換処理が既に実行中です: {path}") from exc
        yield
    finally:
        os.close(descriptor)


def _complete_pending(state: dict[str, Any], state_path: Path) -> Path:
    pending = state["pending"]
    if not isinstance(pending, dict):
        raise MatsuiTxnError("完了対象のpendingがありません")
    destination = Path(pending["output"])
    expected = pending["content"].encode("utf-8")
    if destination.exists():
        try:
            actual = destination.read_bytes()
        except OSError as exc:
            raise MatsuiTxnError(f"保留中の出力を読み込めません: {destination}: {exc}") from exc
        if actual != expected:
            raise MatsuiTxnError(f"保留中の出力内容が一致しません: {destination}")
    else:
        write_new_file(destination, pending["content"])

    for identity in pending["identities"]:
        state["processed"][identity] = {
            "output": str(destination),
            "processed_at": pending["created_at"],
        }
    state["pending"] = None
    save_import_state(state_path, state)
    return destination


def recover_pending(state: dict[str, Any], state_path: Path) -> int:
    pending = state["pending"]
    if pending is None:
        return 0
    message_count = len(pending["identities"])
    destination = _complete_pending(state, state_path)
    print(f"RECOVERED messages={message_count} output={destination}")
    return message_count


def commit_import(
    state: dict[str, Any],
    state_path: Path,
    destination: Path,
    content: str,
    identities: Iterable[str],
) -> None:
    destination = destination.resolve()
    if destination.exists():
        raise MatsuiTxnError(f"出力ファイルが既に存在します: {destination}")
    state["pending"] = {
        "identities": list(identities),
        "output": str(destination),
        "content": content,
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "created_at": _utc_now_iso(),
    }
    save_import_state(state_path, state)
    _complete_pending(state, state_path)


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
    parser.add_argument(
        "--state",
        type=Path,
        help="取り込み済み状態ファイル（既定: OUTPUT_DIR/.matsui-email-to-txn-state.json）",
    )
    parser.add_argument(
        "--mark-existing",
        action="store_true",
        help="対象メールをtxn化せず取り込み済みとして登録する",
    )
    return parser


def _run(args: argparse.Namespace, state_path: Path) -> int:
    state = load_import_state(state_path)
    recover_pending(state, state_path)
    paths = find_eml_files(args.inputs)

    if args.mark_existing:
        scan = scan_target_identities(paths)
        if not scan.identities:
            raise MatsuiTxnError("取り込み済みにする松井証券メールが見つかりません")
        marked_at = _utc_now_iso()
        marked = already_processed = 0
        for identity in scan.identities:
            if identity in state["processed"]:
                already_processed += 1
                continue
            state["processed"][identity] = {"output": None, "processed_at": marked_at}
            marked += 1
        save_import_state(state_path, state)
        print(
            f"MARKED messages={marked} already_processed={already_processed} "
            f"ignored_messages={scan.ignored_messages} duplicate_messages={scan.duplicate_messages} "
            f"state={state_path}"
        )
        return 0

    settings = load_settings(args.config)
    result = read_trades(paths, settings, set(state["processed"]))
    if not result.trades:
        if result.processed_messages:
            print(
                "SUMMARY transactions=0 postings=0 selected_messages=0 "
                f"processed_messages={result.processed_messages} "
                f"ignored_messages={result.ignored_messages} "
                f"duplicate_messages={result.duplicate_messages} output=-"
            )
            return 0
        raise MatsuiTxnError("松井証券の投資信託買付が見つかりません")

    destination = output_path(args.output_dir, datetime.now().astimezone()).resolve()
    content = render_transactions(result.trades, settings)
    commit_import(state, state_path, destination, content, result.selected_identities)
    transaction_count = len({trade.occurred_on for trade in result.trades})
    print(
        f"SUMMARY transactions={transaction_count} postings={len(result.trades)} "
        f"selected_messages={result.selected_messages} "
        f"processed_messages={result.processed_messages} "
        f"ignored_messages={result.ignored_messages} "
        f"duplicate_messages={result.duplicate_messages} output={destination}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    state_path = args.state or args.output_dir / ".matsui-email-to-txn-state.json"
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    try:
        with exclusive_state_lock(lock_path):
            return _run(args, state_path)
    except (MatsuiTxnError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
