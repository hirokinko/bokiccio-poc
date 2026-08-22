from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from bokiccio_poc.google_drive_prefix_download import (
    DriveDownloadError,
    download_file,
    list_matching_files,
    preflight_files,
    resolve_folder_id,
    validate_folder,
)


class FakeRequest:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return self.response


class FakeFiles:
    def __init__(self, pages=None, content=b""):
        self.pages = pages or {}
        self.content = content
        self.list_calls = []
        self.media_calls = []
        self.get_response = None

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return FakeRequest(self.pages[kwargs.get("pageToken")])

    def get_media(self, **kwargs):
        self.media_calls.append(kwargs)
        return self.content

    def get(self, **kwargs):
        return FakeRequest(self.get_response)


class FakeService:
    def __init__(self, files):
        self._files = files

    def files(self):
        return self._files


class FakeDownloader:
    def __init__(self, handle, request, chunksize):
        self.handle = handle
        self.request = request
        self.chunksize = chunksize
        self.finished = False

    def next_chunk(self):
        if not self.finished:
            self.handle.write(self.request)
            self.finished = True
        return None, True


class GoogleDrivePrefixDownloadTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_resolves_folder_id_and_url(self):
        folder_id = "1AbC_def-234"
        self.assertEqual(folder_id, resolve_folder_id(folder_id))
        self.assertEqual(
            folder_id,
            resolve_folder_id(f"https://drive.google.com/drive/u/0/folders/{folder_id}?usp=drive_link"),
        )
        with self.assertRaisesRegex(DriveDownloadError, "フォルダIDが不正"):
            resolve_folder_id("bad/id")
        with self.assertRaisesRegex(DriveDownloadError, "フォルダURLではありません"):
            resolve_folder_id(f"https://example.com/folders/{folder_id}")

    def test_lists_all_pages_and_filters_prefix_and_folders(self):
        pages = {
            None: {
                "files": [
                    {"id": "1", "name": "target-a.csv", "mimeType": "text/csv", "trashed": False},
                    {"id": "2", "name": "other.csv", "mimeType": "text/csv", "trashed": False},
                ],
                "nextPageToken": "next",
            },
            "next": {
                "files": [
                    {
                        "id": "3", "name": "target-folder",
                        "mimeType": "application/vnd.google-apps.folder", "trashed": False,
                    },
                    {"id": "4", "name": "target-b.csv", "mimeType": "text/csv", "trashed": False},
                    {"id": "5", "name": "Target-c.csv", "mimeType": "text/csv", "trashed": False},
                ]
            },
        }
        fake_files = FakeFiles(pages)
        result = list_matching_files(FakeService(fake_files), "folder-id", "target-")

        self.assertEqual(5, result.scanned_count)
        self.assertEqual(["target-a.csv", "target-b.csv"], [item["name"] for item in result.files])
        self.assertEqual("'folder-id' in parents and trashed = false", fake_files.list_calls[0]["q"])
        self.assertTrue(fake_files.list_calls[0]["includeItemsFromAllDrives"])
        self.assertEqual("next", fake_files.list_calls[1]["pageToken"])

    def test_validates_folder_metadata(self):
        fake_files = FakeFiles()
        fake_files.get_response = {
            "id": "folder-id", "name": "対象フォルダ",
            "mimeType": "application/vnd.google-apps.folder",
        }
        self.assertEqual("対象フォルダ", validate_folder(FakeService(fake_files), "folder-id")["name"])
        fake_files.get_response = {"id": "file-id", "name": "file.csv", "mimeType": "text/csv"}
        with self.assertRaisesRegex(DriveDownloadError, "フォルダではありません"):
            validate_folder(FakeService(fake_files), "file-id")

    def test_preflight_rejects_native_unsafe_undownloadable_and_duplicate(self):
        with self.assertRaisesRegex(DriveDownloadError, "ネイティブ"):
            preflight_files(
                [{
                    "id": "1", "name": "target", "mimeType": "application/vnd.google-apps.document",
                    "capabilities": {"canDownload": True},
                }],
                self.root,
            )
        with self.assertRaisesRegex(DriveDownloadError, "安全でない"):
            preflight_files(
                [{
                    "id": "1", "name": "../target.csv", "mimeType": "text/csv",
                    "capabilities": {"canDownload": True},
                }],
                self.root,
            )
        with self.assertRaisesRegex(DriveDownloadError, "権限"):
            preflight_files(
                [{
                    "id": "1", "name": "target.csv", "mimeType": "text/csv",
                    "capabilities": {"canDownload": False},
                }],
                self.root,
            )
        with self.assertRaisesRegex(DriveDownloadError, "複数"):
            preflight_files(
                [
                    {"id": "1", "name": "target.csv", "mimeType": "text/csv", "capabilities": {"canDownload": True}},
                    {"id": "2", "name": "target.csv", "mimeType": "text/csv", "capabilities": {"canDownload": True}},
                ],
                self.root,
            )

    def test_downloads_validates_and_protects_existing_file(self):
        content = "利用明細\n".encode("utf-8")
        metadata = {
            "id": "file-id",
            "name": "target.csv",
            "mimeType": "text/csv",
            "size": str(len(content)),
            "md5Checksum": hashlib.md5(content, usedforsecurity=False).hexdigest(),
            "capabilities": {"canDownload": True},
        }
        fake_files = FakeFiles(content=content)
        service = FakeService(fake_files)
        destination = self.root / "target.csv"

        self.assertTrue(
            download_file(
                service, metadata, destination, overwrite=False, downloader_factory=FakeDownloader
            )
        )
        self.assertEqual(content, destination.read_bytes())
        self.assertEqual(0o600, destination.stat().st_mode & 0o777)
        self.assertFalse(
            download_file(
                service, metadata, destination, overwrite=False, downloader_factory=FakeDownloader
            )
        )

        replacement = b"replacement\n"
        metadata["size"] = str(len(replacement))
        metadata["md5Checksum"] = hashlib.md5(replacement, usedforsecurity=False).hexdigest()
        fake_files.content = replacement
        self.assertTrue(
            download_file(
                service, metadata, destination, overwrite=True, downloader_factory=FakeDownloader
            )
        )
        self.assertEqual(replacement, destination.read_bytes())

    def test_checksum_mismatch_does_not_leave_destination(self):
        content = b"content"
        metadata = {
            "id": "file-id",
            "name": "target.csv",
            "mimeType": "text/csv",
            "size": str(len(content)),
            "md5Checksum": "0" * 32,
            "capabilities": {"canDownload": True},
        }
        destination = self.root / "target.csv"
        with self.assertRaisesRegex(DriveDownloadError, "MD5"):
            download_file(
                FakeService(FakeFiles(content=content)),
                metadata,
                destination,
                overwrite=False,
                downloader_factory=FakeDownloader,
            )
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
