#!/usr/bin/env python3
"""指定したGmailラベルのメールを1時間窓ごとに保存してアーカイブ・既読化する。"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


GMAIL_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
STATE_VERSION = 1
MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class GmailExportError(RuntimeError):
    """設定、状態、またはGmail応答を安全に処理できない場合のエラー。"""


@dataclass(frozen=True)
class HourWindow:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class WindowResult:
    candidate_count: int
    exported_ids: tuple[str, ...]
    existing_ids: tuple[str, ...]
    archived_ids: tuple[str, ...]


def local_timezone_name() -> str:
    tzinfo = datetime.now().astimezone().tzinfo
    return getattr(tzinfo, "key", None) or os.environ.get("TZ") or "UTC"


def load_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise GmailExportError(f"IANAタイムゾーンが見つかりません: {name}") from exc


def parse_hour(value: str, timezone: ZoneInfo) -> datetime:
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise GmailExportError(f"日時をISO 8601形式で解釈できません: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    else:
        parsed = parsed.astimezone(timezone)
    if parsed.minute or parsed.second or parsed.microsecond:
        raise GmailExportError(f"日時は正時で指定してください: {value}")
    return parsed


def floor_hour(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def iter_hour_windows(start: datetime, end: datetime, timezone: ZoneInfo) -> Iterable[HourWindow]:
    cursor = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    while cursor < end_utc:
        next_cursor = min(cursor + timedelta(hours=1), end_utc)
        yield HourWindow(cursor.astimezone(timezone), next_cursor.astimezone(timezone))
        cursor = next_cursor


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
            temporary_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, mode)
        os.replace(temporary_name, path)
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _atomic_json(path: Path, document: dict[str, Any]) -> None:
    data = (json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write(path, data)


@contextmanager
def exclusive_lock(path: Path):
    """同じ状態ファイルを使う複数プロセスの同時実行を拒否する。"""

    try:
        import fcntl
    except ImportError as exc:
        raise GmailExportError("排他ロックにはfcntlを利用できるUnix環境が必要です") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise GmailExportError(f"同じ状態を使う抽出処理が既に実行中です: {path}") from exc
        yield
    finally:
        os.close(descriptor)


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def load_state(
    path: Path,
    *,
    label_id: str,
    query: str,
    timezone_name: str,
) -> datetime | None:
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GmailExportError(f"状態ファイルが不正です: {path}: {exc}") from exc
    expected = {
        "version": STATE_VERSION,
        "label_id": label_id,
        "query": query,
        "timezone": timezone_name,
    }
    for key, value in expected.items():
        if document.get(key) != value:
            raise GmailExportError(
                f"状態ファイルの{key}が今回の指定と一致しません: "
                f"{path} ({document.get(key)!r} != {value!r})"
            )
    next_start = document.get("next_start")
    if not isinstance(next_start, str):
        raise GmailExportError(f"状態ファイルにnext_startがありません: {path}")
    try:
        parsed = datetime.fromisoformat(next_start.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GmailExportError(f"状態ファイルのnext_startが不正です: {path}") from exc
    if parsed.tzinfo is None:
        raise GmailExportError(f"状態ファイルのnext_startにタイムゾーンがありません: {path}")
    return parsed


def save_state(
    path: Path,
    *,
    label_id: str,
    label_name: str,
    query: str,
    timezone_name: str,
    next_start: datetime,
) -> None:
    _atomic_json(
        path,
        {
            "version": STATE_VERSION,
            "label_id": label_id,
            "label_name": label_name,
            "query": query,
            "timezone": timezone_name,
            "next_start": _utc_iso(next_start),
        },
    )


def _validate_token_scopes(credentials: Any, token_path: Path) -> None:
    if not credentials.has_scopes([GMAIL_MODIFY_SCOPE]):
        raise GmailExportError(
            "OAuthトークンにgmail.modify権限がありません。"
            f"トークンを削除して再認証してください: {token_path}"
        )


def build_gmail_service(credentials_path: Path, token_path: Path) -> Any:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise GmailExportError(
            "Gmail API依存がありません。"
            "`uv sync` を実行してください"
        ) from exc

    credentials = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(token_path)
        _validate_token_scopes(credentials, token_path)
    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                credentials_path,
                [GMAIL_MODIFY_SCOPE],
            )
            credentials = flow.run_local_server(port=0)
        _atomic_write(token_path, credentials.to_json().encode("utf-8"))
    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


def resolve_label(service: Any, label_value: str, user_id: str = "me") -> dict[str, str]:
    response = service.users().labels().list(userId=user_id).execute()
    labels = response.get("labels", [])
    matches = [label for label in labels if label.get("id") == label_value or label.get("name") == label_value]
    if not matches:
        raise GmailExportError(f"Gmailラベルが見つかりません: {label_value}")
    if len(matches) > 1:
        raise GmailExportError(f"Gmailラベル名とIDが複数候補に一致しました: {label_value}")
    label = matches[0]
    if not isinstance(label.get("id"), str) or not isinstance(label.get("name"), str):
        raise GmailExportError(f"Gmailラベル応答が不正です: {label!r}")
    return {"id": label["id"], "name": label["name"]}


def _date_query(window: HourWindow, extra_query: str) -> str:
    start_date = window.start.date() - timedelta(days=1)
    end_date = window.end.date() + timedelta(days=1)
    query = f"after:{start_date:%Y/%m/%d} before:{end_date:%Y/%m/%d}"
    return f"{query} {extra_query}".strip()


def list_message_ids(
    service: Any,
    *,
    user_id: str,
    label_id: str,
    query: str,
) -> list[str]:
    message_ids: list[str] = []
    page_token: str | None = None
    while True:
        arguments: dict[str, Any] = {
            "userId": user_id,
            "labelIds": [label_id],
            "q": query,
            "maxResults": 500,
            "includeSpamTrash": False,
        }
        if page_token:
            arguments["pageToken"] = page_token
        response = service.users().messages().list(**arguments).execute()
        for message in response.get("messages", []):
            message_id = message.get("id")
            if isinstance(message_id, str):
                message_ids.append(message_id)
        page_token = response.get("nextPageToken")
        if not page_token:
            return list(dict.fromkeys(message_ids))


def _message_headers(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for header in payload.get("headers", []):
        name = header.get("name")
        value = header.get("value")
        if isinstance(name, str) and isinstance(value, str):
            headers[name] = value
    return headers


def _decode_raw(raw: str) -> bytes:
    try:
        padded = raw + "=" * (-len(raw) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise GmailExportError("Gmailのrawメッセージをbase64urlとして復元できません") from exc


def archive_message(service: Any, *, user_id: str, message_id: str) -> None:
    """メッセージからINBOXとUNREADラベルを外してアーカイブ・既読化する。"""

    service.users().messages().modify(
        userId=user_id,
        id=message_id,
        body={"removeLabelIds": ["INBOX", "UNREAD"]},
    ).execute()


def export_window(
    service: Any,
    *,
    user_id: str,
    label: dict[str, str],
    extra_query: str,
    output_root: Path,
    window: HourWindow,
) -> WindowResult:
    query = _date_query(window, extra_query)
    message_ids = list_message_ids(
        service,
        user_id=user_id,
        label_id=label["id"],
        query=query,
    )
    start_ms = int(window.start.timestamp() * 1000)
    end_ms = int(window.end.timestamp() * 1000)
    window_dir = output_root / window.start.strftime("%Y/%m/%d/%H")
    window_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(window_dir, 0o700)
    exported_ids: list[str] = []
    existing_ids: list[str] = []
    archived_ids: list[str] = []

    for message_id in message_ids:
        if not MESSAGE_ID_RE.fullmatch(message_id):
            raise GmailExportError(f"安全でないGmailメッセージIDです: {message_id!r}")
        metadata = service.users().messages().get(
            userId=user_id,
            id=message_id,
            format="metadata",
            metadataHeaders=["From", "To", "Cc", "Subject", "Date", "Message-ID"],
        ).execute()
        try:
            internal_date = int(metadata["internalDate"])
        except (KeyError, TypeError, ValueError) as exc:
            raise GmailExportError(f"internalDateが不正です: message={message_id}") from exc
        if not start_ms <= internal_date < end_ms:
            continue
        if label["id"] not in metadata.get("labelIds", []):
            continue

        eml_path = window_dir / f"{message_id}.eml"
        metadata_path = window_dir / f"{message_id}.json"
        if eml_path.exists() and metadata_path.exists():
            existing_ids.append(message_id)
        else:
            raw_message = service.users().messages().get(
                userId=user_id,
                id=message_id,
                format="raw",
            ).execute()
            raw = raw_message.get("raw")
            if not isinstance(raw, str):
                raise GmailExportError(f"rawメッセージがありません: message={message_id}")
            _atomic_write(eml_path, _decode_raw(raw))
            _atomic_json(
                metadata_path,
                {
                    "id": message_id,
                    "thread_id": metadata.get("threadId"),
                    "internal_date": internal_date,
                    "received_at": _utc_iso(datetime.fromtimestamp(internal_date / 1000, UTC)),
                    "label_ids": metadata.get("labelIds", []),
                    "headers": _message_headers(metadata.get("payload", {})),
                    "size_estimate": raw_message.get("sizeEstimate", metadata.get("sizeEstimate")),
                },
            )
            exported_ids.append(message_id)

        archive_message(service, user_id=user_id, message_id=message_id)
        archived_ids.append(message_id)

    _atomic_json(
        window_dir / "manifest.json",
        {
            "window_start": _utc_iso(window.start),
            "window_end": _utc_iso(window.end),
            "timezone": str(window.start.tzinfo),
            "label": label,
            "query": extra_query,
            "candidate_count": len(message_ids),
            "exported_ids": sorted(exported_ids),
            "existing_ids": sorted(existing_ids),
            "archived_ids": sorted(archived_ids),
        },
    )
    return WindowResult(
        len(message_ids),
        tuple(exported_ids),
        tuple(existing_ids),
        tuple(archived_ids),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True, help="Gmailラベルの表示名またはID（完全一致）")
    parser.add_argument("--credentials", required=True, type=Path, help="デスクトップOAuthクライアントJSON")
    parser.add_argument(
        "--token",
        type=Path,
        default=Path.home() / ".config" / "bokiccio-poc" / "gmail-token.json",
        help="OAuthトークン保存先",
    )
    parser.add_argument("--output", required=True, type=Path, help="抽出メールの保存先（リポジトリ外を推奨）")
    parser.add_argument("--state", type=Path, help="状態ファイル（既定: OUTPUT/.gmail-hourly-state.json）")
    parser.add_argument("--since", help="初回開始正時（ISO 8601）。状態ファイルがある場合は指定不可")
    parser.add_argument("--until", help="終了正時（ISO 8601）。省略時は直近の完了済み正時")
    parser.add_argument("--timezone", default=local_timezone_name(), help="IANAタイムゾーン名")
    parser.add_argument("--query", default="", help="追加のGmail検索クエリ")
    parser.add_argument("--user-id", default="me", help="Gmail API userId（既定: me）")
    return parser


def _run(args: argparse.Namespace, state_path: Path) -> int:
    timezone = load_timezone(args.timezone)
    until = parse_hour(args.until, timezone) if args.until else floor_hour(datetime.now(timezone))
    service = build_gmail_service(args.credentials, args.token)
    label = resolve_label(service, args.label, args.user_id)
    saved_start = load_state(
        state_path,
        label_id=label["id"],
        query=args.query,
        timezone_name=args.timezone,
    )
    if saved_start is not None and args.since:
        raise GmailExportError("状態ファイルがある場合は--sinceを指定できません")
    if saved_start is None and not args.since:
        raise GmailExportError("初回実行では--sinceに開始正時を指定してください")
    start = saved_start.astimezone(timezone) if saved_start else parse_hour(args.since, timezone)
    if until < start:
        raise GmailExportError(f"終了日時が開始日時より前です: {until.isoformat()} < {start.isoformat()}")

    total_exported = 0
    total_archived = 0
    window_count = 0
    for window in iter_hour_windows(start, until, timezone):
        result = export_window(
            service,
            user_id=args.user_id,
            label=label,
            extra_query=args.query,
            output_root=args.output,
            window=window,
        )
        total_exported += len(result.exported_ids)
        total_archived += len(result.archived_ids)
        window_count += 1
        save_state(
            state_path,
            label_id=label["id"],
            label_name=label["name"],
            query=args.query,
            timezone_name=args.timezone,
            next_start=window.end,
        )
        print(
            f"WINDOW {window.start.isoformat()}..{window.end.isoformat()} "
            f"candidates={result.candidate_count} exported={len(result.exported_ids)} "
            f"existing={len(result.existing_ids)} archived={len(result.archived_ids)}"
        )
    print(
        f"SUMMARY windows={window_count} exported={total_exported} "
        f"archived={total_archived} next_start={_utc_iso(until)}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    state_path = args.state or args.output / ".gmail-hourly-state.json"
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    try:
        with exclusive_lock(lock_path):
            return _run(args, state_path)
    except (GmailExportError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # GmailクライアントのHttpError等をCLIエラーへ変換する。
        print(f"error: Gmail API request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
