#!/usr/bin/env python3
"""Google Driveフォルダ直下から指定プレフィックスの通常ファイルをダウンロードする。"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import unquote, urlparse


DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
GOOGLE_APPS_MIME_PREFIX = "application/vnd.google-apps."
FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class DriveDownloadError(RuntimeError):
    """Driveの検索、メタデータ、または保存を安全に処理できない場合のエラー。"""


@dataclass(frozen=True)
class SearchResult:
    scanned_count: int
    files: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class DownloadResult:
    downloaded: tuple[Path, ...]
    skipped: tuple[Path, ...]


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


def resolve_folder_id(value: str) -> str:
    candidate = value.strip()
    if "://" in candidate:
        parsed = urlparse(candidate)
        if parsed.scheme != "https" or parsed.hostname != "drive.google.com":
            raise DriveDownloadError(f"Google DriveフォルダURLではありません: {value}")
        match = re.search(r"/folders/([^/]+)", parsed.path)
        if not match:
            raise DriveDownloadError(f"URLにDriveフォルダIDがありません: {value}")
        candidate = unquote(match.group(1))
    if not FOLDER_ID_RE.fullmatch(candidate):
        raise DriveDownloadError(f"DriveフォルダIDが不正です: {value}")
    return candidate


def build_drive_service(credentials_path: Path, token_path: Path) -> Any:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise DriveDownloadError(
            "Google Drive API依存がありません。"
            "`uv sync` を実行してください"
        ) from exc

    credentials = None
    if token_path.exists():
        try:
            credentials = Credentials.from_authorized_user_file(
                token_path, [DRIVE_READONLY_SCOPE]
            )
        except (ValueError, TypeError) as exc:
            raise DriveDownloadError(f"Drive OAuthトークンが不正です: {token_path}") from exc
    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                credentials_path, [DRIVE_READONLY_SCOPE]
            )
            credentials = flow.run_local_server(port=0)
        _atomic_write(token_path, credentials.to_json().encode("utf-8"))
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


def validate_folder(service: Any, folder_id: str) -> dict[str, Any]:
    metadata = service.files().get(
        fileId=folder_id,
        fields="id,name,mimeType",
        supportsAllDrives=True,
    ).execute()
    if metadata.get("mimeType") != FOLDER_MIME_TYPE:
        raise DriveDownloadError(f"指定IDはGoogle Driveフォルダではありません: {folder_id}")
    return metadata


def list_matching_files(service: Any, folder_id: str, prefix: str) -> SearchResult:
    if not prefix:
        raise DriveDownloadError("プレフィックスは空でない文字列で指定してください")
    files: list[dict[str, Any]] = []
    scanned_count = 0
    page_token: str | None = None
    while True:
        arguments: dict[str, Any] = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "spaces": "drive",
            "pageSize": 1000,
            "fields": (
                "nextPageToken,incompleteSearch,"
                "files(id,name,mimeType,size,md5Checksum,trashed,capabilities(canDownload))"
            ),
            "includeItemsFromAllDrives": True,
            "supportsAllDrives": True,
        }
        if page_token:
            arguments["pageToken"] = page_token
        response = service.files().list(**arguments).execute()
        if response.get("incompleteSearch") is True:
            raise DriveDownloadError("Google Drive検索が不完全な結果を返しました")
        page_files = response.get("files", [])
        if not isinstance(page_files, list):
            raise DriveDownloadError("Google Driveのファイル一覧応答が不正です")
        scanned_count += len(page_files)
        for item in page_files:
            if not isinstance(item, dict):
                raise DriveDownloadError("Google Driveのファイルメタデータが不正です")
            name = item.get("name")
            if (
                isinstance(name, str)
                and name.startswith(prefix)
                and item.get("mimeType") != FOLDER_MIME_TYPE
                and item.get("trashed") is not True
            ):
                files.append(item)
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return SearchResult(scanned_count, tuple(sorted(files, key=lambda item: (item["name"], item.get("id", "")))))


def _safe_destination(output_dir: Path, name: object) -> Path:
    if not isinstance(name, str) or not name or name in {".", ".."}:
        raise DriveDownloadError(f"Driveファイル名が不正です: {name!r}")
    if Path(name).name != name or "/" in name or "\\" in name or "\0" in name:
        raise DriveDownloadError(f"ローカル保存に安全でないDriveファイル名です: {name!r}")
    return output_dir / name


def preflight_files(files: Iterable[dict[str, Any]], output_dir: Path) -> list[tuple[dict[str, Any], Path]]:
    prepared: list[tuple[dict[str, Any], Path]] = []
    seen_destinations: set[Path] = set()
    for item in files:
        file_id = item.get("id")
        name = item.get("name")
        mime_type = item.get("mimeType")
        if not isinstance(file_id, str) or not file_id:
            raise DriveDownloadError(f"DriveファイルIDが不正です: {name!r}")
        if not isinstance(mime_type, str) or not mime_type:
            raise DriveDownloadError(f"DriveファイルのMIME種別が不正です: {name!r}")
        if mime_type.startswith(GOOGLE_APPS_MIME_PREFIX):
            raise DriveDownloadError(
                f"Google Workspaceネイティブファイルはエクスポート形式の指定が必要です: {name} ({mime_type})"
            )
        capabilities = item.get("capabilities")
        if not isinstance(capabilities, dict) or capabilities.get("canDownload") is not True:
            raise DriveDownloadError(f"ダウンロード権限がありません: {name}")
        destination = _safe_destination(output_dir, name)
        if destination in seen_destinations:
            raise DriveDownloadError(f"同じ名前の対象ファイルが複数あります: {name}")
        seen_destinations.add(destination)
        prepared.append((item, destination))
    return prepared


def _file_md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_download(path: Path, metadata: dict[str, Any]) -> None:
    expected_size = metadata.get("size")
    if expected_size is not None:
        try:
            size = int(expected_size)
        except (TypeError, ValueError) as exc:
            raise DriveDownloadError(f"Driveファイルサイズが不正です: {metadata.get('name')}") from exc
        if path.stat().st_size != size:
            raise DriveDownloadError(
                f"ダウンロードサイズが一致しません: {metadata.get('name')} "
                f"({path.stat().st_size} != {size})"
            )
    expected_md5 = metadata.get("md5Checksum")
    if expected_md5 is not None and _file_md5(path).lower() != str(expected_md5).lower():
        raise DriveDownloadError(f"ダウンロードMD5が一致しません: {metadata.get('name')}")


def download_file(
    service: Any,
    metadata: dict[str, Any],
    destination: Path,
    *,
    overwrite: bool,
    downloader_factory: Callable[..., Any] | None = None,
) -> bool:
    """対象を保存し、ダウンロード時はTrue、既存スキップ時はFalseを返す。"""

    if destination.exists() and not overwrite:
        if not destination.is_file():
            raise DriveDownloadError(f"出力先に通常ファイル以外が存在します: {destination}")
        return False
    if downloader_factory is None:
        try:
            from googleapiclient.http import MediaIoBaseDownload
        except ImportError as exc:
            raise DriveDownloadError(
                "Google Drive API依存がありません。"
                "`uv sync` を実行してください"
            ) from exc
        downloader_factory = MediaIoBaseDownload

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        request = service.files().get_media(
            fileId=metadata["id"], supportsAllDrives=True
        )
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=f".{destination.name}.", delete=False
        ) as handle:
            temporary_name = handle.name
            downloader = downloader_factory(handle, request, chunksize=1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            handle.flush()
            os.fsync(handle.fileno())
        temporary_path = Path(temporary_name)
        _validate_download(temporary_path, metadata)
        os.chmod(temporary_path, 0o600)
        if overwrite:
            os.replace(temporary_path, destination)
            temporary_name = None
        else:
            try:
                os.link(temporary_path, destination)
            except FileExistsError:
                return False
        return True
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def download_files(
    service: Any,
    prepared: Iterable[tuple[dict[str, Any], Path]],
    *,
    overwrite: bool,
    downloader_factory: Callable[..., Any] | None = None,
) -> DownloadResult:
    downloaded: list[Path] = []
    skipped: list[Path] = []
    for metadata, destination in prepared:
        if download_file(
            service,
            metadata,
            destination,
            overwrite=overwrite,
            downloader_factory=downloader_factory,
        ):
            downloaded.append(destination)
            print(f"DOWNLOADED {metadata['name']} -> {destination}")
        else:
            skipped.append(destination)
            print(f"SKIPPED existing={destination}")
    return DownloadResult(tuple(downloaded), tuple(skipped))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", required=True, help="Google DriveフォルダIDまたはフォルダURL")
    parser.add_argument("--prefix", required=True, help="対象ファイル名のプレフィックス（大文字小文字を区別）")
    parser.add_argument("--credentials", required=True, type=Path, help="デスクトップOAuthクライアントJSON")
    parser.add_argument(
        "--token",
        type=Path,
        default=Path.home() / ".config" / "bokiccio-poc" / "drive-token.json",
        help="Drive OAuthトークン保存先",
    )
    parser.add_argument("--output", type=Path, default=Path(".tmp"), help="出力先（既定: .tmp）")
    parser.add_argument("--overwrite", action="store_true", help="既存ファイルを原子的に置換する")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        folder_id = resolve_folder_id(args.folder)
        service = build_drive_service(args.credentials, args.token)
        folder = validate_folder(service, folder_id)
        result = list_matching_files(service, folder_id, args.prefix)
        prepared = preflight_files(result.files, args.output)
        downloads = download_files(service, prepared, overwrite=args.overwrite)
        print(
            f"SUMMARY folder={folder.get('name', folder_id)!r} scanned={result.scanned_count} "
            f"matched={len(result.files)} downloaded={len(downloads.downloaded)} "
            f"skipped={len(downloads.skipped)} output={args.output}"
        )
        return 0
    except (DriveDownloadError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # GoogleクライアントのHttpError等をCLIエラーへ変換する。
        print(f"error: Google Drive API request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
