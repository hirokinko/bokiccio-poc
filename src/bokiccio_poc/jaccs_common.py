#!/usr/bin/env python3
"""JACCSカードCSVとTackler形式帳簿の共通処理。"""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from .paths import config_path


JACCS_ACCOUNT = "負債:クレジットカード:カードA"
UNKNOWN_ACCOUNT = "費用:その他:使途不明金"
DEFAULT_RULES_PATH = config_path("jaccs_merchants.json")
PLANNED_SECTION = "お支払予定表"
PLANNED_DATE_HEADER = "お支払い年月日"
PLANNED_TOTAL_HEADER = "合計金額(円)"
DATE_RE = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
TXN_HEADER_RE = re.compile(r"(?m)^(\d{4}-\d{2}-\d{2})\s+(.+)$")


class JaccsFormatError(ValueError):
    """JACCS CSVまたは帳簿を解釈できない場合のエラー。"""


@dataclass(frozen=True)
class MerchantProfile:
    key: str
    payee: str
    account: str
    comment: str | None = None


@dataclass(frozen=True)
class MerchantRule:
    patterns: tuple[str, ...]
    profile: MerchantProfile
    amounts: frozenset[int] | None = None
    days: frozenset[int] | None = None

    def matches(self, value: str, amount: int, used_on: date) -> bool:
        return (
            any(pattern in value for pattern in self.patterns)
            and (self.amounts is None or amount in self.amounts)
            and (self.days is None or used_on.day in self.days)
        )


@dataclass(frozen=True)
class MerchantRules:
    rules: tuple[MerchantRule, ...]
    compatible_keys: tuple[frozenset[str], ...]

    def compatible(self, first: str, second: str) -> bool:
        if first == second:
            return True
        return any(first in group and second in group for group in self.compatible_keys)


@dataclass(frozen=True)
class StatementEntry:
    used_on: date
    merchant: str
    amount: int
    line_number: int

    @property
    def profile(self) -> MerchantProfile:
        return classify_merchant(self.merchant, self.amount, self.used_on)


@dataclass(frozen=True)
class ScheduledPayment:
    due_on: date
    amount: int
    line_number: int


@dataclass(frozen=True)
class StatementData:
    entries: tuple[StatementEntry, ...]
    planned_payments: tuple[ScheduledPayment, ...]


@dataclass(frozen=True)
class LedgerEntry:
    used_on: date
    payee: str
    amount: int
    source: Path
    line_number: int

    @property
    def profile(self) -> MerchantProfile:
        return classify_merchant(self.payee, self.amount, self.used_on)


@dataclass(frozen=True)
class MatchResult:
    matched: tuple[StatementEntry, ...]
    missing: tuple[StatementEntry, ...]


def _read_csv_text(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise JaccsFormatError(f"文字コードをCP932またはUTF-8として解釈できません: {path}")


def _parse_date(value: str) -> date | None:
    match = DATE_RE.fullmatch(value.strip())
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _parse_yen(value: str, *, path: Path, line_number: int) -> int:
    normalized = unicodedata.normalize("NFKC", value).replace(",", "").strip()
    try:
        amount = Decimal(normalized)
    except InvalidOperation as exc:
        raise JaccsFormatError(
            f"円金額を解釈できません: {path}:{line_number}: {value!r}"
        ) from exc
    if amount != amount.to_integral_value():
        raise JaccsFormatError(f"円金額が整数ではありません: {path}:{line_number}: {value!r}")
    return int(amount)


def read_statement_data(path: str | Path) -> StatementData:
    """JACCS CSVから利用明細と、存在する場合はお支払予定表を読み取る。"""

    csv_path = Path(path)
    rows = list(csv.reader(io.StringIO(_read_csv_text(csv_path), newline="")))
    header_index = next(
        (index for index, row in enumerate(rows) if row and row[0].strip() == "ご利用年月日"),
        None,
    )
    if header_index is None:
        raise JaccsFormatError(f"利用明細ヘッダーが見つかりません: {csv_path}")

    headers = [unicodedata.normalize("NFKC", item).strip() for item in rows[header_index]]
    try:
        merchant_index = next(i for i, value in enumerate(headers) if value.startswith("ご利用店名"))
        amount_index = headers.index("ご利用金額(円)")
    except (StopIteration, ValueError) as exc:
        raise JaccsFormatError(f"必要な列が見つかりません: {csv_path}") from exc

    planned_section_index = next(
        (
            index
            for index, row in enumerate(rows[header_index + 1 :], start=header_index + 1)
            if row and unicodedata.normalize("NFKC", row[0]).strip() == PLANNED_SECTION
        ),
        None,
    )
    statement_end = planned_section_index if planned_section_index is not None else len(rows)
    entries: list[StatementEntry] = []
    for row_index, row in enumerate(
        rows[header_index + 1 : statement_end],
        start=header_index + 2,
    ):
        if not row:
            continue
        used_on = _parse_date(row[0])
        if used_on is None:
            continue
        if max(merchant_index, amount_index) >= len(row):
            raise JaccsFormatError(f"列数が不足しています: {csv_path}:{row_index}")
        entries.append(
            StatementEntry(
                used_on=used_on,
                merchant=row[merchant_index].strip(),
                amount=_parse_yen(row[amount_index], path=csv_path, line_number=row_index),
                line_number=row_index,
            )
        )

    if not entries:
        raise JaccsFormatError(f"利用明細が見つかりません: {csv_path}")

    planned_payments: list[ScheduledPayment] = []
    if planned_section_index is not None:
        planned_header_index = next(
            (
                index
                for index, row in enumerate(
                    rows[planned_section_index + 1 :],
                    start=planned_section_index + 1,
                )
                if row
                and unicodedata.normalize("NFKC", row[0]).strip() == PLANNED_DATE_HEADER
            ),
            None,
        )
        if planned_header_index is None:
            raise JaccsFormatError(f"お支払予定表のヘッダーが見つかりません: {csv_path}")
        planned_headers = [
            unicodedata.normalize("NFKC", item).strip() for item in rows[planned_header_index]
        ]
        try:
            planned_amount_index = planned_headers.index(PLANNED_TOTAL_HEADER)
        except ValueError as exc:
            raise JaccsFormatError(
                f"お支払予定表に{PLANNED_TOTAL_HEADER}列がありません: {csv_path}"
            ) from exc

        for row_index, row in enumerate(
            rows[planned_header_index + 1 :],
            start=planned_header_index + 2,
        ):
            if not row or not any(item.strip() for item in row):
                if planned_payments:
                    break
                continue
            first_value = unicodedata.normalize("NFKC", row[0]).strip()
            if first_value == "以降合計":
                break
            due_on = _parse_date(first_value)
            if due_on is None:
                raise JaccsFormatError(
                    f"お支払予定日を解釈できません: {csv_path}:{row_index}: {row[0]!r}"
                )
            if planned_amount_index >= len(row):
                raise JaccsFormatError(
                    f"お支払予定表の列数が不足しています: {csv_path}:{row_index}"
                )
            amount = _parse_yen(
                row[planned_amount_index],
                path=csv_path,
                line_number=row_index,
            )
            if amount <= 0:
                raise JaccsFormatError(
                    f"お支払予定金額は正の整数である必要があります: "
                    f"{csv_path}:{row_index}: {amount}"
                )
            planned_payments.append(ScheduledPayment(due_on, amount, row_index))
        if not planned_payments:
            raise JaccsFormatError(f"お支払予定が見つかりません: {csv_path}")

    return StatementData(tuple(entries), tuple(planned_payments))


def read_statement(path: str | Path) -> list[StatementEntry]:
    """確定・未確定どちらのJACCS CSVからも利用明細だけを読み取る。"""

    return list(read_statement_data(path).entries)


def _searchable(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).upper()
    normalized = normalized.replace("ー", "-").replace("―", "-").replace("−", "-")
    return re.sub(r"[^0-9A-Z一-龠ぁ-んァ-ヶ]+", "", normalized)


def _nonempty_string(value: object, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise JaccsFormatError(f"{location} は空でない文字列で指定してください")
    return value.strip()


def _integer_condition(
    value: object,
    location: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> frozenset[int] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise JaccsFormatError(f"{location} は空でない整数配列で指定してください")
    if any(type(item) is not int for item in value):
        raise JaccsFormatError(f"{location} は整数配列で指定してください")
    if minimum is not None and any(item < minimum for item in value):
        raise JaccsFormatError(f"{location} は{minimum}以上で指定してください")
    if maximum is not None and any(item > maximum for item in value):
        raise JaccsFormatError(f"{location} は{maximum}以下で指定してください")
    return frozenset(value)


def _load_merchant_rules(path: Path) -> MerchantRules:
    try:
        rules_text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise JaccsFormatError(f"加盟店ルールはUTF-8で保存してください: {path}") from exc
    try:
        document = json.loads(rules_text)
    except json.JSONDecodeError as exc:
        raise JaccsFormatError(
            f"加盟店ルールJSONが不正です: {path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(document, dict):
        raise JaccsFormatError(f"加盟店ルールのルートはオブジェクトで指定してください: {path}")
    if document.get("version") != 1:
        raise JaccsFormatError(f"加盟店ルールのversionは1を指定してください: {path}")

    compatible_value = document.get("compatible_keys", [])
    if not isinstance(compatible_value, list):
        raise JaccsFormatError(f"compatible_keysは配列で指定してください: {path}")
    compatible_keys: list[frozenset[str]] = []
    for index, group in enumerate(compatible_value):
        location = f"{path}:compatible_keys[{index}]"
        if not isinstance(group, list) or len(group) < 2:
            raise JaccsFormatError(f"{location} は2件以上の文字列配列で指定してください")
        keys = frozenset(_nonempty_string(item, location) for item in group)
        if len(keys) < 2:
            raise JaccsFormatError(f"{location} には異なるキーを2件以上指定してください")
        compatible_keys.append(keys)

    rules_value = document.get("rules")
    if not isinstance(rules_value, list) or not rules_value:
        raise JaccsFormatError(f"rulesは空でない配列で指定してください: {path}")
    rules: list[MerchantRule] = []
    for index, value in enumerate(rules_value):
        location = f"{path}:rules[{index}]"
        if not isinstance(value, dict):
            raise JaccsFormatError(f"{location} はオブジェクトで指定してください")
        patterns_value = value.get("patterns")
        if not isinstance(patterns_value, list) or not patterns_value:
            raise JaccsFormatError(f"{location}.patterns は空でない文字列配列で指定してください")
        patterns = tuple(
            _searchable(_nonempty_string(pattern, f"{location}.patterns"))
            for pattern in patterns_value
        )
        if any(not pattern for pattern in patterns):
            raise JaccsFormatError(f"{location}.patterns は記号だけでは指定できません")
        comment_value = value.get("comment")
        comment = None if comment_value is None else _nonempty_string(comment_value, f"{location}.comment")
        rules.append(
            MerchantRule(
                patterns=patterns,
                profile=MerchantProfile(
                    key=_nonempty_string(value.get("key"), f"{location}.key"),
                    payee=_nonempty_string(value.get("payee"), f"{location}.payee"),
                    account=_nonempty_string(value.get("account"), f"{location}.account"),
                    comment=comment,
                ),
                amounts=_integer_condition(value.get("amounts"), f"{location}.amounts"),
                days=_integer_condition(value.get("days"), f"{location}.days", minimum=1, maximum=31),
            )
        )
    return MerchantRules(tuple(rules), tuple(compatible_keys))


@lru_cache(maxsize=1)
def _default_merchant_rules() -> MerchantRules:
    return _load_merchant_rules(DEFAULT_RULES_PATH)


def load_merchant_rules(path: str | Path | None = None) -> MerchantRules:
    """加盟店ルールを読み、構造を検証する。省略時はリポジトリ既定値を使う。"""

    return _default_merchant_rules() if path is None else _load_merchant_rules(Path(path))


def classify_merchant(
    raw: str,
    amount: int,
    used_on: date,
    rules: MerchantRules | None = None,
) -> MerchantProfile:
    """明細名または帳簿の取引名を、JSONルールに従って分類する。"""

    value = _searchable(raw)
    for rule in (rules or _default_merchant_rules()).rules:
        if rule.matches(value, amount, used_on):
            return rule.profile
    payee = unicodedata.normalize("NFKC", raw).strip() or "JACCSカード利用"
    return MerchantProfile(f"RAW:{value}", payee, UNKNOWN_ACCOUNT)


def render_transactions(
    entries: Iterable[StatementEntry],
    rules: MerchantRules | None = None,
) -> str:
    blocks: list[str] = []
    for entry in entries:
        profile = classify_merchant(entry.merchant, entry.amount, entry.used_on, rules)
        expense = f"    {profile.account}  {entry.amount} JPY"
        if profile.comment:
            expense += f"     ; {profile.comment}"
        blocks.append(
            "\n".join(
                (
                    f"{entry.used_on.isoformat()}  '{profile.payee}",
                    expense,
                    f"    {JACCS_ACCOUNT}",
                )
            )
        )
    return "\n\n".join(blocks) + "\n"


def _jpy_amount(line: str) -> int | None:
    content = line.split(";", 1)[0]
    matches = re.findall(r"(-?\d[\d,]*(?:\.\d+)?)\s+JPY\b", content)
    if not matches:
        return None
    amount = Decimal(matches[-1].replace(",", ""))
    if amount != amount.to_integral_value():
        return None
    return int(amount)


def _target_posting(line: str) -> bool:
    return re.match(rf"^\s*{re.escape(JACCS_ACCOUNT)}(?:\s|$)", line) is not None


def read_ledger_entries(paths: Iterable[str | Path]) -> list[LedgerEntry]:
    entries: list[LedgerEntry] = []
    ledger_files: list[Path] = []
    for value in paths:
        path = Path(value)
        if path.is_dir():
            ledger_files.extend(sorted(path.rglob("*.txn")))
        elif path.is_file():
            ledger_files.append(path)
        else:
            raise JaccsFormatError(f"帳簿パスが存在しません: {path}")

    for path in ledger_files:
        text = path.read_text(encoding="utf-8")
        headers = list(TXN_HEADER_RE.finditer(text))
        for index, header in enumerate(headers):
            block_end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
            block = text[header.start() : block_end]
            lines = block.splitlines()
            target_lines = [line for line in lines[1:] if _target_posting(line)]
            if not target_lines:
                continue

            target_amounts = [_jpy_amount(line) for line in target_lines]
            explicit = [amount for amount in target_amounts if amount is not None]
            if explicit:
                liability_amount = sum(explicit)
            else:
                other_total = sum(
                    amount
                    for line in lines[1:]
                    if not _target_posting(line) and (amount := _jpy_amount(line)) is not None
                )
                liability_amount = -other_total

            charge = -liability_amount
            if charge <= 0:
                continue
            raw_payee = header.group(2).strip()
            payee = raw_payee.lstrip("*!'").strip()
            line_number = text.count("\n", 0, header.start()) + 1
            entries.append(
                LedgerEntry(
                    used_on=date.fromisoformat(header.group(1)),
                    payee=payee,
                    amount=charge,
                    source=path,
                    line_number=line_number,
                )
            )
    return entries


def match_entries(
    statement_entries: Iterable[StatementEntry],
    ledger_entries: Iterable[LedgerEntry],
    *,
    date_window: int = 14,
    rules: MerchantRules | None = None,
) -> MatchResult:
    """明細を金額・加盟店・近接日で照合し、未入力明細を返す。"""

    statement = list(statement_entries)
    ledger = list(ledger_entries)
    merchant_rules = rules or _default_merchant_rules()
    used_ledger: set[int] = set()
    matched_ids: set[int] = set()
    groups: dict[tuple[date, str], list[tuple[int, StatementEntry]]] = defaultdict(list)
    for index, entry in enumerate(statement):
        profile = classify_merchant(entry.merchant, entry.amount, entry.used_on, merchant_rules)
        groups[(entry.used_on, profile.key)].append((index, entry))

    def find_candidate(group: list[tuple[int, StatementEntry]], amount: int) -> int | None:
        representative = group[0][1]
        representative_profile = classify_merchant(
            representative.merchant,
            representative.amount,
            representative.used_on,
            merchant_rules,
        )
        candidates: list[tuple[int, int]] = []
        for ledger_index, ledger_entry in enumerate(ledger):
            if ledger_index in used_ledger or ledger_entry.amount != amount:
                continue
            day_delta = abs((ledger_entry.used_on - representative.used_on).days)
            if day_delta > date_window:
                continue
            ledger_profile = classify_merchant(
                ledger_entry.payee,
                ledger_entry.amount,
                ledger_entry.used_on,
                merchant_rules,
            )
            if merchant_rules.compatible(representative_profile.key, ledger_profile.key):
                candidates.append((day_delta, ledger_index))
        if not candidates:
            return None
        return min(candidates)[1]

    for _, group in sorted(groups.items(), key=lambda item: item[0]):
        if len(group) > 1:
            candidate = find_candidate(group, sum(entry.amount for _, entry in group))
            if candidate is not None:
                used_ledger.add(candidate)
                matched_ids.update(index for index, _ in group)
                continue
        for index, entry in group:
            candidate = find_candidate([(index, entry)], entry.amount)
            if candidate is not None:
                used_ledger.add(candidate)
                matched_ids.add(index)

    return MatchResult(
        matched=tuple(entry for index, entry in enumerate(statement) if index in matched_ids),
        missing=tuple(entry for index, entry in enumerate(statement) if index not in matched_ids),
    )
