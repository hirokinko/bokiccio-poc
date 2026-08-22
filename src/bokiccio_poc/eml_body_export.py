#!/usr/bin/env python3
"""EMLファイルの本文をデコードし、受信時刻別のUTF-8テキストへ保存する。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from email import policy
from email.message import Message
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class EmlBodyExportError(RuntimeError):
    """EMLの解析または出力を安全に継続できない場合のエラー。"""


class _ReadableHTMLParser(HTMLParser):
    _BLOCK_TAGS = {
        "address", "article", "aside", "blockquote", "br", "div", "footer",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main",
        "nav", "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
    }
    _HIDDEN_TAGS = {"script", "style"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self._HIDDEN_TAGS:
            self._hidden_depth += 1
        elif not self._hidden_depth and tag in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._HIDDEN_TAGS:
            self._hidden_depth = max(0, self._hidden_depth - 1)
        elif not self._hidden_depth and tag in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self._chunks.append(data)

    def text(self) -> str:
        text = "".join(self._chunks).replace("\r\n", "\n").replace("\r", "\n")
        lines = [re.sub(r"[\t\f\v ]+", " ", line).strip() for line in text.split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        undecoded = part.get_payload()
        return undecoded if isinstance(undecoded, str) else ""

    charset = part.get_content_charset()
    if charset:
        try:
            return payload.decode(charset, errors="replace")
        except LookupError:
            pass
    for fallback in ("utf-8", "iso-2022-jp", "cp932"):
        try:
            return payload.decode(fallback)
        except UnicodeDecodeError:
            continue
    return payload.decode("utf-8", errors="replace")


def _normalize_plain_text(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return value.strip()


def _html_to_text(value: str) -> str:
    parser = _ReadableHTMLParser()
    parser.feed(value)
    parser.close()
    return parser.text()


def extract_body(message: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        if part.get_content_disposition() == "attachment" or part.get_filename():
            continue
        content_type = part.get_content_type()
        if content_type == "text/plain":
            text = _normalize_plain_text(_decode_part(part))
            if text:
                plain_parts.append(text)
        elif content_type == "text/html":
            text = _html_to_text(_decode_part(part))
            if text:
                html_parts.append(text)
    selected = plain_parts if plain_parts else html_parts
    return "\n\n".join(selected).strip()


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def received_datetime(eml_path: Path, message: Message) -> datetime:
    metadata_path = eml_path.with_suffix(".json")
    if metadata_path.exists():
        try:
            document = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EmlBodyExportError(f"隣接JSONを読み取れません: {metadata_path}: {exc}") from exc
        received_at = _parse_iso_datetime(document.get("received_at"))
        if received_at is not None:
            return received_at

    date_header = message.get("Date")
    if date_header:
        try:
            parsed = parsedate_to_datetime(str(date_header))
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return datetime.fromtimestamp(eml_path.stat().st_mtime, UTC)


def find_eml_files(inputs: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for input_path in inputs:
        if not input_path.exists():
            raise EmlBodyExportError(f"入力が見つかりません: {input_path}")
        if input_path.is_file():
            if input_path.suffix.lower() != ".eml":
                raise EmlBodyExportError(f".emlファイルではありません: {input_path}")
            found.append(input_path)
        elif input_path.is_dir():
            found.extend(path for path in input_path.rglob("*") if path.is_file() and path.suffix.lower() == ".eml")
        else:
            raise EmlBodyExportError(f"通常ファイルまたはディレクトリではありません: {input_path}")
    return sorted(set(path.resolve() for path in found))


def _atomic_write_text(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    data = (body.rstrip("\n") + "\n").encode("utf-8")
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


def export_eml(eml_path: Path, output_root: Path, timezone: ZoneInfo) -> Path:
    try:
        message = BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
    except (OSError, ValueError) as exc:
        raise EmlBodyExportError(f"EMLを解析できません: {eml_path}: {exc}") from exc
    received_at = received_datetime(eml_path, message).astimezone(timezone)
    output_path = output_root / received_at.strftime("%Y%m%d%H") / f"{eml_path.stem}.txt"
    _atomic_write_text(output_path, extract_body(message))
    return output_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help=".emlファイルまたは再帰走査するディレクトリ")
    parser.add_argument("--output", type=Path, default=Path(".tmp"), help="出力先（既定: .tmp）")
    parser.add_argument("--timezone", default="Asia/Tokyo", help="出力ディレクトリに使うIANAタイムゾーン")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        try:
            timezone = ZoneInfo(args.timezone)
        except ZoneInfoNotFoundError as exc:
            raise EmlBodyExportError(f"IANAタイムゾーンが見つかりません: {args.timezone}") from exc
        eml_files = find_eml_files(args.inputs)
        destinations: dict[Path, Path] = {}
        for eml_path in eml_files:
            destination = export_eml(eml_path, args.output, timezone)
            previous = destinations.get(destination)
            if previous is not None and previous != eml_path:
                raise EmlBodyExportError(
                    f"出力先が重複します: {destination} ({previous}, {eml_path})"
                )
            destinations[destination] = eml_path
            print(f"EXPORTED {eml_path} -> {destination}")
        print(f"SUMMARY exported={len(destinations)} output={args.output}")
        return 0
    except (EmlBodyExportError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
