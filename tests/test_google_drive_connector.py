"""Google Drive adapter against a small Drive made of MockTransport.

Reply and error bodies have the shapes in Google's Drive API v3 documentation. Nothing here
was checked against a live account.
"""

import io
import json
import re

import docx
import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers import google_drive
from arc.services.connector_providers.base import (
    ProviderAuthError,
    ProviderCredential,
    ProviderCursorExpired,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderValidationError,
)
from arc.services.connector_providers.fake_google import FakeGoogleDriveProvider
from arc.services.connector_providers.google_drive import GoogleDriveProviderAdapter

FOLDER = "application/vnd.google-apps.folder"
ROOT = "folder-root-0001"
SUB = "folder-sub-00001"
CREDENTIAL = ProviderCredential(ConnectorProvider.GOOGLE_DRIVE, "token-for-tests")


def _pdf(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _docx(text: str) -> bytes:
    document = docx.Document()
    document.add_paragraph(text)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def _error(status: int, reason: str, **extra) -> httpx.Response:
    entry = {"domain": "global", "reason": reason, "message": reason, **extra}
    return httpx.Response(status, json={"error": {"errors": [entry], "code": status}})


class Drive:
    def __init__(self):
        self.files = {ROOT: {"id": ROOT, "name": "Root", "mimeType": FOLDER}}
        self.content = {}
        self.changes = []
        self.requests = []
        self.answers = {}  # path suffix -> response, to force a failure

    def add(self, file_id, mime, content=b"", parent=ROOT, **extra):
        self.files[file_id] = {
            "id": file_id,
            "name": f"{file_id} name",
            "mimeType": mime,
            "parents": [parent],
            "size": str(len(content)),
            "modifiedTime": "2026-01-11T10:00:00.000Z",
            "capabilities": {"canDownload": True},
            **extra,
        }
        self.content[file_id] = content
        return self.files[file_id]

    def change(self, file_id, removed=False):
        entry = {"changeType": "file", "fileId": file_id, "removed": removed}
        if not removed:
            entry["file"] = self.files[file_id]
        self.changes.append(entry)

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path.removeprefix("/drive/v3")
        query = dict(request.url.params)
        for suffix, response in self.answers.items():
            if path.endswith(suffix):
                return response
        if path == "/changes/startPageToken":
            return httpx.Response(200, json={"startPageToken": str(len(self.changes))})
        if path == "/changes":
            start = int(query["pageToken"])
            end = start + int(query["pageSize"])
            body = {"changes": self.changes[start:end]}
            if end < len(self.changes):
                body["nextPageToken"] = str(end)
            else:
                body["newStartPageToken"] = str(len(self.changes))
            return httpx.Response(200, json=body)
        if path == "/files":
            parents = re.findall(r"'([\w-]+)' in parents", query["q"])
            folders = f"mimeType = '{FOLDER}'" in query["q"]
            found = [
                f
                for f in self.files.values()
                if set(f.get("parents", [])) & set(parents)
                and (f["mimeType"] == FOLDER) == folders
                and not f.get("trashed")
            ]
            start = int(query.get("pageToken", 0))
            end = start + int(query["pageSize"])
            body = {"files": found[start:end]}
            if end < len(found):
                body["nextPageToken"] = str(end)
            return httpx.Response(200, json=body)
        file_id = path.split("/")[2]
        if path.endswith("/export") or query.get("alt") == "media":
            return httpx.Response(200, content=self.content[file_id])
        if file_id not in self.files:
            return _error(404, "notFound")
        return httpx.Response(200, json=self.files[file_id])

    def adapter(self):
        return GoogleDriveProviderAdapter(httpx.AsyncClient(transport=httpx.MockTransport(self)))


async def _read_all(adapter, cursor=None, limit=100):
    records, deleted = {}, []
    while True:
        page = await adapter.fetch(CREDENTIAL, ROOT, cursor, limit)
        records |= {record.source_id: record for record in page.records}
        deleted += page.deleted
        cursor = page.cursor
        if not page.has_more:
            return records, deleted, cursor


def _library():
    drive = Drive()
    drive.files[SUB] = {"id": SUB, "name": "Sub", "mimeType": FOLDER, "parents": [ROOT]}
    drive.add("file-doc", "application/vnd.google-apps.document", b"\xef\xbb\xbfLeave is 25 days.")
    drive.add("file-sheet", "application/vnd.google-apps.spreadsheet", b"plan,price\nbasic,10")
    drive.add("file-pdf", "application/pdf", _pdf("Refunds are accepted within 30 days"), SUB)
    drive.add(
        "file-word",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        _docx("The office closes at six in the evening."),
        SUB,
    )
    return drive


async def test_first_read_pages_through_subfolders_and_reads_each_kind():
    drive = _library()
    drive.add("file-image", "image/png", b"\x89PNG")
    drive.add("file-shortcut", "application/vnd.google-apps.shortcut")
    drive.add("file-outside", "text/plain", b"Not in the folder that was named.", "other-folder-1")

    records, deleted, cursor = await _read_all(drive.adapter(), limit=2)

    assert sorted(records) == ["file-doc", "file-pdf", "file-sheet", "file-word"]
    assert records["file-doc"].content == "file-doc name\n\nLeave is 25 days."
    assert "Only the first sheet" in records["file-sheet"].content
    assert "Refunds are accepted within 30 days" in records["file-pdf"].content
    assert "closes at six" in records["file-word"].content
    assert json.loads(cursor).keys() == {"token", "drive", "tree"}
    assert not deleted


async def test_later_reads_report_changes_moves_and_the_trash():
    drive = _library()
    adapter = drive.adapter()
    first = await adapter.fetch(CREDENTIAL, ROOT, None, 1)
    # Changed while the first read is still going on.
    drive.content["file-doc"] = b"Leave is 30 days."
    drive.change("file-doc")
    _, _, cursor = await _read_all(adapter, first.cursor, 1)

    drive.files["file-sheet"]["parents"] = ["other-folder-1"]
    drive.change("file-sheet")
    drive.files["file-pdf"]["trashed"] = True
    drive.change("file-pdf")
    drive.change("file-word", removed=True)
    records, deleted, cursor = await _read_all(adapter, cursor, 2)

    assert "Leave is 30 days." in records["file-doc"].content
    assert sorted(deleted) == ["file-pdf", "file-sheet", "file-word"]
    assert await _read_all(adapter, cursor) == ({}, [], cursor)


@pytest.mark.parametrize("change", ["trashed", "moved"])
async def test_a_folder_that_leaves_reads_everything_again(change):
    drive = _library()
    _, _, cursor = await _read_all(drive.adapter())
    if change == "trashed":
        drive.files[SUB]["trashed"] = True
    else:
        drive.files[SUB]["parents"] = ["other-folder-1"]

    with pytest.raises(ProviderCursorExpired):
        await drive.adapter().fetch(CREDENTIAL, ROOT, cursor)

    assert sorted((await _read_all(drive.adapter()))[0]) == ["file-doc", "file-sheet"]


async def test_too_big_refused_and_forbidden_files_are_skipped_never_forced(monkeypatch):
    monkeypatch.setattr(google_drive, "MAX_FILE_BYTES", 100)
    drive = Drive()
    drive.add("file-big", "text/plain", b"x" * 101)
    drive.add("file-big-export", "application/vnd.google-apps.document", b"y" * 101)
    drive.add("file-locked", "text/plain", b"secret", capabilities={"canDownload": False})
    drive.add("file-abusive", "text/plain", b"malware")
    drive.answers["/files/file-abusive"] = _error(403, "cannotDownloadAbusiveFile")
    drive.add("file-ok", "text/plain", b"This one is small and may be read.")

    records, _, _ = await _read_all(drive.adapter())

    assert list(records) == ["file-ok"]
    fetched = [str(r.url) for r in drive.requests]
    assert not any("acknowledgeAbuse" in url for url in fetched)
    assert not any("file-big?" in url or "file-locked" in url for url in fetched)


@pytest.mark.parametrize(
    "response, error",
    [
        (_error(429, "rateLimitExceeded"), ProviderRateLimitError),
        (_error(403, "userRateLimitExceeded"), ProviderRateLimitError),
        (_error(403, "domainPolicy"), ProviderAuthError),
        (_error(401, "authError"), ProviderAuthError),
        (_error(404, "notFound"), ProviderValidationError),
        (httpx.Response(200, content=b"<html>"), ProviderResponseError),
        (httpx.Response(200, json={"mimeType": FOLDER, "driveId": "a' or"}), ProviderResponseError),
    ],
)
async def test_refusals_and_malformed_answers(response, error):
    drive = Drive()
    drive.answers[f"/files/{ROOT}"] = response
    with pytest.raises(error) as raised:
        await drive.adapter().fetch(CREDENTIAL, ROOT)
    assert type(raised.value) is error  # the sync loop sorts errors by exact type


async def test_an_expired_change_token_reads_from_the_beginning():
    drive = _library()
    _, _, cursor = await _read_all(drive.adapter())
    drive.answers["/changes"] = _error(400, "invalid", location="pageToken")
    with pytest.raises(ProviderCursorExpired):
        await drive.adapter().fetch(CREDENTIAL, ROOT, cursor)


async def test_a_shared_drive_is_searched_and_followed_as_one():
    drive = Drive()
    drive.files[ROOT]["driveId"] = ROOT
    drive.add("file-team", "text/plain", b"The team meets on Mondays at ten.")
    records, _, cursor = await _read_all(drive.adapter())
    await drive.adapter().fetch(CREDENTIAL, ROOT, cursor)

    assert list(records) == ["file-team"]
    searches = [r.url.params for r in drive.requests if r.url.path.endswith("/v3/files")]
    assert all(p["corpora"] == "drive" and p["driveId"] == ROOT for p in searches)
    assert drive.requests[-1].url.params["driveId"] == ROOT


async def test_fake_has_a_second_page_a_change_and_a_deletion():
    fake = FakeGoogleDriveProvider()
    records, _, cursor = await _read_all(fake)
    assert len(records) == 3
    changed, deleted, cursor = await _read_all(fake, cursor)
    assert list(changed) == ["fake-file-1"] and deleted == ["fake-file-2"]
    assert await _read_all(fake, cursor) == ({}, [], cursor)
