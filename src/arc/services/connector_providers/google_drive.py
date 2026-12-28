"""Google Drive connector: the files of one folder or one shared drive, subfolders included.

The first read takes the change token before it lists, so nothing that happens meanwhile is lost.
Later reads follow Drive's change log from that token.

A change to a folder says nothing about the files under it. The cursor therefore keeps a
fingerprint of the folder tree, and when a folder is added, moved, trashed or removed,
everything is read again: that finds the files that came and removes those that left.

shortcut: an added empty folder also reads everything again, and the folder tree is listed on
every page. Keep the folder ids outside the cursor if folders change often or number thousands.
"""

import hashlib
import json
from typing import Any, Dict, List, Optional, Set

import httpx
from starlette.concurrency import run_in_threadpool

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderCredential,
    ProviderCursorExpired,
    ProviderFetchResult,
    ProviderRecord,
    ProviderResponseError,
    ProviderValidationError,
    decode_cursor,
)
from arc.services.connector_providers.google_api import (
    ID_RE,
    GoogleReply,
    check_reply,
    google_get,
    google_id,
    json_object,
    objects,
    optional_text,
)
from arc.services.document_extraction import ExtractionError, extract

DRIVE_URL = "https://www.googleapis.com/drive/v3"

_FOLDER = "application/vnd.google-apps.folder"
_DOCUMENT = "application/vnd.google-apps.document"
_SPREADSHEET = "application/vnd.google-apps.spreadsheet"
_PRESENTATION = "application/vnd.google-apps.presentation"
_EXPORTS = {_DOCUMENT: "text/plain", _SPREADSHEET: "text/csv", _PRESENTATION: "text/plain"}
#: Uploaded files that document extraction reads. Everything else is skipped, shortcuts included.
_FILES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
    "text/markdown",
    "text/x-markdown",
}
#: Google's own export limit, used for downloads too.
MAX_FILE_BYTES = 10 * 1024 * 1024
#: Each file can be one download, so a page stays small enough for one short request.
FILES_PER_PAGE = 20
MAX_FOLDERS = 2000
_FOLDERS_PER_QUERY = 40

#: Refusals that concern one file. Never forced: no acknowledgeAbuse.
_SKIP_REASONS = frozenset(
    {
        "cannotDownloadAbusiveFile",
        "cannotDownloadFile",
        "cannotExportFile",
        "downloadRestrictedForRevision",
        "exportSizeLimitExceeded",
        "fileNotDownloadable",
        "fileNotExportable",
        "insufficientFilePermissions",
    }
)

_FILE_FIELDS = (
    "id,name,mimeType,size,createdTime,modifiedTime,trashed,parents,webViewLink,"
    "capabilities/canDownload,lastModifyingUser/displayName"
)


def validate_drive_target(target: str) -> str:
    """The id from the address of a folder or shared drive."""
    if not target or len(target) < 10 or not ID_RE.fullmatch(target):
        raise ProviderValidationError(
            "Google Drive connector target must be the id of a folder or shared drive"
        )
    return target


class GoogleDriveProviderAdapter:
    """httpx-based Drive adapter; endpoints are code-defined constants."""

    provider = ConnectorProvider.GOOGLE_DRIVE

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_drive_target(target)
        position = decode_cursor(cursor, "token", "drive", "tree")
        size = max(1, min(int(limit), FILES_PER_PAGE))
        root = await self._root(credential, target)
        if cursor is None:
            drive = google_id(root["driveId"]) if root.get("driveId") else ""
            token = await self._start_token(credential, drive)
        else:
            drive, token = position["drive"], position["token"]
        folders = sorted(await self._folders(credential, target, drive))
        tree = hashlib.sha256(",".join(folders).encode()).hexdigest()[:16]
        if cursor is None:
            position = {"token": token, "drive": drive, "tree": tree, "after": ""}
        if "after" in position:
            return await self._list(credential, target, position, folders, size)
        if tree != position["tree"]:
            raise ProviderCursorExpired("The folders changed")
        return await self._changes(credential, target, position, set(folders), size)

    async def _list(
        self,
        credential: ProviderCredential,
        target: str,
        position: Dict[str, str],
        folders: List[str],
        size: int,
    ) -> ProviderFetchResult:
        """One page of the first read: a few folders at a time, in the order of their ids."""
        chunk = [f for f in folders if f > position["after"]][:_FOLDERS_PER_QUERY]
        records: List[ProviderRecord] = []
        after = dict(position)
        if chunk:
            payload = await self._search(
                credential,
                position["drive"],
                f"({_in(chunk)}) and mimeType != '{_FOLDER}' and trashed = false",
                f"nextPageToken,incompleteSearch,files({_FILE_FIELDS})",
                size,
                position.get("page"),
            )
            if payload.get("incompleteSearch"):
                # A partial list would remove the documents that are missing from it.
                raise ProviderResponseError("Drive did not search everything")
            for file in objects(payload, "files"):
                record = await self._read(credential, target, file)
                if record:
                    records.append(record)
            if payload.get("nextPageToken"):
                after["page"] = str(payload["nextPageToken"])
            else:
                after.pop("page", None)
                after["after"] = chunk[-1]
        has_more = bool(chunk) and ("page" in after or chunk[-1] != folders[-1])
        if not has_more:
            after = {key: position[key] for key in ("token", "drive", "tree")}
        return ProviderFetchResult(
            provider=self.provider, records=records, cursor=json.dumps(after), has_more=has_more
        )

    async def _changes(
        self,
        credential: ProviderCredential,
        target: str,
        position: Dict[str, str],
        folders: Set[str],
        size: int,
    ) -> ProviderFetchResult:
        params: Dict[str, Any] = {
            "pageToken": position["token"],
            "pageSize": size,
            "includeRemoved": "true",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "fields": "nextPageToken,newStartPageToken,"
            f"changes(removed,fileId,file({_FILE_FIELDS}))",
        }
        if position["drive"]:
            params["driveId"] = position["drive"]
        reply = await self._get(credential, f"{DRIVE_URL}/changes", params)
        _check_token(reply)
        payload = json_object(reply)

        found: Dict[str, Optional[ProviderRecord]] = {}
        for change in objects(payload, "changes"):
            if "fileId" not in change:
                continue  # a change to a shared drive itself
            file_id = google_id(change["fileId"])
            file = change.get("file")
            if change.get("removed") or not isinstance(file, dict):
                found[file_id] = None
                continue
            if file.get("mimeType") == _FOLDER:
                continue  # covered by the fingerprint of the tree
            parents = file.get("parents")
            inside = isinstance(parents, list) and any(p in folders for p in parents)
            found[file_id] = (
                await self._read(credential, target, file)
                if inside and not file.get("trashed")
                else None
            )

        more = payload.get("nextPageToken")
        token = more or payload.get("newStartPageToken")
        if not isinstance(token, str) or not token:
            raise ProviderResponseError("Drive sent no token to continue with")
        return ProviderFetchResult(
            provider=self.provider,
            records=[record for record in found.values() if record],
            cursor=json.dumps({**position, "token": token}),
            has_more=bool(more),
            deleted=tuple(file_id for file_id, record in found.items() if record is None),
        )

    async def _root(self, credential: ProviderCredential, target: str) -> dict:
        """A shared drive is also found here: its id is the id of its top folder."""
        reply = await self._get(
            credential,
            f"{DRIVE_URL}/files/{target}",
            {"fields": "id,mimeType,driveId,trashed", "supportsAllDrives": "true"},
        )
        root = json_object(reply)
        if root.get("mimeType") != _FOLDER or root.get("trashed"):
            raise ProviderValidationError("The Google Drive target is not a folder in use")
        return root

    async def _start_token(self, credential: ProviderCredential, drive: str) -> str:
        params = {"supportsAllDrives": "true"}
        if drive:
            params["driveId"] = drive
        reply = await self._get(credential, f"{DRIVE_URL}/changes/startPageToken", params)
        token = json_object(reply).get("startPageToken")
        if not isinstance(token, str) or not token:
            raise ProviderResponseError("Drive sent no start token")
        return token

    async def _folders(self, credential: ProviderCredential, target: str, drive: str) -> Set[str]:
        """The target and every folder under it."""
        found, level = {target}, [target]
        while level:
            below: List[str] = []
            for start in range(0, len(level), _FOLDERS_PER_QUERY):
                parents = _in(level[start : start + _FOLDERS_PER_QUERY])
                page = None
                while True:
                    payload = await self._search(
                        credential,
                        drive,
                        f"({parents}) and mimeType = '{_FOLDER}' and trashed = false",
                        "nextPageToken,incompleteSearch,files(id)",
                        1000,
                        page,
                    )
                    if payload.get("incompleteSearch"):
                        raise ProviderResponseError("Drive did not search everything")
                    for file in objects(payload, "files"):
                        folder = google_id(file.get("id"))
                        if folder not in found:
                            found.add(folder)
                            below.append(folder)
                    if len(found) > MAX_FOLDERS:
                        raise ProviderValidationError(
                            "The Google Drive target has too many folders"
                        )
                    page = payload.get("nextPageToken")
                    if not page:
                        break
            level = below
        return found

    async def _search(
        self,
        credential: ProviderCredential,
        drive: str,
        query: str,
        fields: str,
        size: int,
        page: Optional[str],
    ) -> dict:
        params: Dict[str, Any] = {
            "q": query,
            "fields": fields,
            "pageSize": size,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if drive:
            params |= {"corpora": "drive", "driveId": drive}
        if page:
            params["pageToken"] = page
        reply = await self._get(credential, f"{DRIVE_URL}/files", params)
        if page:
            _check_token(reply)
        return json_object(reply)

    async def _read(
        self, credential: ProviderCredential, target: str, file: dict
    ) -> Optional[ProviderRecord]:
        """The record of one file, or None when ARC does not or may not read it."""
        file_id = google_id(file.get("id"))
        name = optional_text(file.get("name"), 500) or "Untitled file"
        mime = file.get("mimeType")
        capabilities = file.get("capabilities")
        if not isinstance(capabilities, dict) or capabilities.get("canDownload") is not True:
            return None
        if mime in _EXPORTS:
            url = f"{DRIVE_URL}/files/{file_id}/export"
            params = {"mimeType": _EXPORTS[mime]}
        elif mime in _FILES and _size(file) <= MAX_FILE_BYTES:
            url = f"{DRIVE_URL}/files/{file_id}"
            params = {"alt": "media", "supportsAllDrives": "true"}
        else:
            return None
        reply = await self._get(credential, url, params, max_bytes=MAX_FILE_BYTES)
        if reply.status == 404 or (reply.status == 403 and reply.reasons & _SKIP_REASONS):
            return None
        if reply.status == 200 and reply.body is None:
            return None
        data = check_reply(reply)
        if mime in _EXPORTS:
            text = data.decode("utf-8-sig", "replace").strip()
            if text and mime == _SPREADSHEET:
                text = f"Only the first sheet of this spreadsheet is included.\n\n{text}"
        else:
            try:
                text = (await run_in_threadpool(extract, data, name)).text
            except ExtractionError:
                return None
        if not text:
            return None
        user = file.get("lastModifyingUser")
        try:
            return ProviderRecord(
                source_id=file_id,
                title=name,
                content=f"{name}\n\n{text}",
                url=optional_text(file.get("webViewLink"), 2000),
                author=optional_text(user.get("displayName"), 255)
                if isinstance(user, dict)
                else None,
                external_created_at=optional_text(file.get("createdTime"), 64),
                external_updated_at=optional_text(file.get("modifiedTime"), 64),
                container_id=target,
            )
        except ValueError as exc:
            raise ProviderResponseError("Drive sent invalid file details") from exc

    async def _get(
        self, credential: ProviderCredential, url: str, params: dict, **limits
    ) -> GoogleReply:
        return await google_get(self.provider, self._client, credential, url, params, **limits)


def _in(folders: List[str]) -> str:
    return " or ".join(f"'{folder}' in parents" for folder in folders)


def _size(file: dict) -> int:
    try:
        return int(file.get("size", 0))
    except (TypeError, ValueError) as exc:
        raise ProviderResponseError("Drive sent an invalid file size") from exc


def _check_token(reply: GoogleReply) -> None:
    if reply.status == 410 or (reply.status == 400 and "pageToken" in reply.locations):
        raise ProviderCursorExpired("Drive no longer knows this page token")
