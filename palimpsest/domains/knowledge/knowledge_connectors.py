"""Bounded read-only clients for approved Google, Microsoft, GitHub and GitLab APIs.

Tokens and HTTP transport are injected by the server. No token is persisted or
included in normalized source records. URLs are constrained to fixed provider
origins and redirects are rejected by the default transport.
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .knowledge_git import admitted_utf8_text, text_mime
from palimpsest.domains.operations.sensitive_paths import is_sensitive_path


def rclone_executable(explicit=None):
    """Return the configured rclone executable; explicit test injection wins."""
    import os

    if explicit is not None:
        return explicit
    return os.environ.get("PALIMPSEST_RCLONE_EXECUTABLE") or "rclone"


class ConnectorError(ValueError):
    def __init__(self, message, *, status=None, transient=False):
        super().__init__(message)
        self.status = status
        self.transient = transient


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_MAX_REFRESH_SKIP_DETAILS = 50


def _append_refresh_skip(details, path, reason_code):
    """Keep a small, content-free record of why an item was not indexed."""
    if len(details) >= _MAX_REFRESH_SKIP_DETAILS:
        return
    safe_path = (
        path
        if isinstance(path, str)
        and len(path) <= 2048
        and not any(ord(char) < 32 or ord(char) == 127 for char in path)
        and _safe_repo_path(path)
        else None
    )
    details.append(
        {
            "path": safe_path,
            "stage": "eligibility",
            "reason_code": reason_code,
        }
    )


def _is_supported_binary_document(path, mime_type, content):
    """Admit binary bytes only for a recognized document extension and signature."""
    name = path.rsplit("/", 1)[-1].lower()
    if name.endswith(".pdf") and mime_type == "application/pdf":
        return content.startswith(b"%PDF-")
    if name.endswith(".docx") and mime_type == _DOCX_MIME:
        return content.startswith(b"PK\x03\x04")
    return False


@dataclass(frozen=True)
class ConnectorLimits:
    max_pages: int = 100
    max_items: int = 10000
    max_bytes: int = 64_000_000
    max_item_bytes: int = 8_000_000
    max_retries: int = 3
    timeout_seconds: float = 15.0
    max_sync_seconds: float = 120.0
    page_size: int = 100


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SafeHTTP:
    """Default transport: HTTPS, fixed host allowlist, no redirects, bounded body."""

    def __init__(self, allowed_hosts, *, allowed_host_suffixes=(), timeout=15):
        self.allowed_hosts = frozenset(allowed_hosts)
        self.allowed_host_suffixes = tuple(allowed_host_suffixes)
        self.timeout = timeout
        self.opener = build_opener(_NoRedirect())

    def __call__(self, method, url, headers=None, body=None, max_bytes=8_000_000):
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or not (
                host in self.allowed_hosts
                or any(
                    host.endswith("." + suffix) for suffix in self.allowed_host_suffixes
                )
            )
            or parsed.username
            or parsed.password
        ):
            raise ConnectorError("provider URL outside approved HTTPS origins")
        request = Request(url, data=body, headers=headers or {}, method=method)
        try:
            response = self.opener.open(request, timeout=self.timeout)
        except HTTPError as exc:
            # Keep response bodies and provider diagnostics out of logs/exceptions.
            try:
                if exc.code in (429, 500, 502, 503, 504):
                    return exc.code, dict(exc.headers), b""
                headers = dict(exc.headers)
                limited = (
                    exc.code == 403 and headers.get("X-RateLimit-Remaining") == "0"
                )
                raise ConnectorError(
                    f"provider request failed with HTTP {exc.code}",
                    status=exc.code,
                    transient=limited,
                ) from None
            finally:
                exc.close()
        except (URLError, TimeoutError, OSError):
            raise ConnectorError("provider request failed") from None
        with response:
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ConnectorError("provider response byte limit exceeded")
            return response.status, dict(response.headers), data


class ProviderClient:
    provider = ""
    hosts = ()

    def __init__(self, token, *, transport=None, limits=None, principal=None):
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 8192
            or "\n" in token
        ):
            raise ConnectorError("server-side provider token required")
        self._token = token
        self.limits = limits or ConnectorLimits()
        self.transport = transport or SafeHTTP(
            self.hosts, timeout=self.limits.timeout_seconds
        )
        self.principal = principal or {
            "agent": self.provider,
            "deployment": self.provider,
        }
        self.bytes_read = 0
        self._started = time.monotonic()

    def _request(self, url, *, method="GET", headers=None, body=None, max_bytes=None):
        headers = {
            "Authorization": self.auth_header(),
            "Accept": "application/json",
            **(headers or {}),
        }
        budget = min(
            max_bytes or self.limits.max_bytes, self.limits.max_bytes - self.bytes_read
        )
        if budget < 0:
            raise ConnectorError("provider sync byte limit exceeded")
        for attempt in range(self.limits.max_retries + 1):
            if time.monotonic() - self._started > self.limits.max_sync_seconds:
                raise ConnectorError("provider sync deadline exceeded")
            status, response_headers, data = self.transport(
                method, url, headers, body, budget
            )
            if (
                status in (429, 500, 502, 503, 504)
                and attempt < self.limits.max_retries
            ):
                delay = min(
                    _retry_delay(response_headers, attempt),
                    max(
                        0,
                        self.limits.max_sync_seconds
                        - (time.monotonic() - self._started),
                    ),
                )
                time.sleep(delay)
                continue
            if status < 200 or status >= 300:
                limited = (
                    status == 403
                    and response_headers.get("X-RateLimit-Remaining") == "0"
                )
                raise ConnectorError(
                    f"provider request failed with HTTP {status}",
                    status=status,
                    transient=limited,
                )
            self.bytes_read += len(data)
            if self.bytes_read > self.limits.max_bytes:
                raise ConnectorError("provider sync byte limit exceeded")
            return data, response_headers
        raise ConnectorError("provider retry budget exhausted")

    def auth_header(self):
        return f"Bearer {self._token}"

    def _json(self, url, headers=None, max_bytes=None):
        data, response_headers = self._request(
            url, headers=headers, max_bytes=max_bytes
        )
        try:
            return json.loads(data.decode("utf-8")), response_headers
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ConnectorError("invalid provider JSON response") from None


class GoogleDriveClient(ProviderClient):
    provider = "google_drive"
    hosts = ("www.googleapis.com",)

    def browse(self, parent_id="root", *, kind="items"):
        """List direct children only; never fetch or return file content."""
        if kind not in {"items", "files", "folders"}:
            raise ConnectorError("unsupported Drive browse kind")
        parent = _opaque(parent_id)
        escaped_parent = parent.replace("\\", "\\\\").replace("'", "\\'")
        fields = "nextPageToken,files(id,name,mimeType,modifiedTime,size)"
        page_token = None
        seen_tokens = set()
        items = []
        for _ in range(self.limits.max_pages):
            params = {
                "q": f"'{escaped_parent}' in parents and trashed = false",
                "pageSize": min(self.limits.page_size, 1000),
                "fields": fields,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            page, _ = self._json(
                "https://www.googleapis.com/drive/v3/files?" + urlencode(params)
            )
            if not isinstance(page, dict) or not isinstance(
                page.get("files", []), list
            ):
                raise ConnectorError("invalid Drive browse response")
            for item in page.get("files", []):
                if not isinstance(item, dict):
                    raise ConnectorError("invalid Drive browse item")
                file_id = _opaque(item.get("id"))
                name = item.get("name")
                mime_type = item.get("mimeType")
                try:
                    name_bytes = (
                        len(name.encode("utf-8")) if isinstance(name, str) else 0
                    )
                except UnicodeError:
                    continue
                if (
                    not isinstance(name, str)
                    or not name
                    or name_bytes > 1024
                    or any(ord(char) < 32 for char in name)
                    or not isinstance(mime_type, str)
                    or len(mime_type) > 256
                ):
                    continue
                item_kind = (
                    "folder"
                    if mime_type == "application/vnd.google-apps.folder"
                    else "file"
                )
                if kind == "files" and item_kind != "file":
                    continue
                if kind == "folders" and item_kind != "folder":
                    continue
                items.append(
                    {
                        "id": file_id,
                        "name": name,
                        "kind": item_kind,
                        "mime_type": mime_type,
                        "modified_at": item.get("modifiedTime"),
                        "size": item.get("size"),
                    }
                )
                if len(items) > self.limits.max_items:
                    raise ConnectorError("Drive browse item limit exceeded")
            page_token = page.get("nextPageToken")
            if not page_token:
                return items
            if (
                not isinstance(page_token, str)
                or len(page_token) > 8192
                or page_token in seen_tokens
            ):
                raise ConnectorError("invalid Drive page token")
            seen_tokens.add(page_token)
        raise ConnectorError("Drive browse page limit exceeded")

    def sync(
        self,
        *,
        file_ids=None,
        folder_ids=None,
        page_token=None,
        export_mime="text/plain",
    ):
        """Fetch only explicitly selected files and descendants of selected folders."""
        fields = "files(id,name,mimeType,modifiedTime,webViewLink,webContentLink,version,md5Checksum,capabilities(canDownload)),nextPageToken"
        file_ids = list(file_ids or [])
        folder_ids = list(folder_ids or [])
        if not file_ids and not folder_ids:
            raise ConnectorError("select Drive files or folders before syncing")
        if len(file_ids) + len(folder_ids) > self.limits.max_items:
            raise ConnectorError("provider item limit exceeded")
        selected = {_opaque(x) for x in file_ids}
        queue = [_opaque(x) for x in folder_ids]
        seen = set()
        metadata = []
        missing_ids = []
        pages = 0
        item_fields = fields.removeprefix("files(").removesuffix(",nextPageToken")
        for file_id in file_ids:
            try:
                file, _ = self._json(
                    f"https://www.googleapis.com/drive/v3/files/{quote(file_id, safe='')}?"
                    + urlencode({"fields": item_fields, "supportsAllDrives": "true"})
                )
            except ConnectorError as exc:
                if exc.status != 404:
                    raise
                missing_ids.append(file_id)
                continue
            metadata.append(file)
        while queue:
            folder = queue.pop(0)
            if folder in seen:
                continue
            seen.add(folder)
            token = None
            while True:
                pages += 1
                if pages > self.limits.max_pages:
                    raise ConnectorError("Drive page limit exceeded")
                params = {
                    "q": f"'{folder}' in parents and trashed = false",
                    "pageSize": min(self.limits.page_size, 1000),
                    "fields": fields,
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                }
                if token:
                    params["pageToken"] = token
                page, _ = self._json(
                    "https://www.googleapis.com/drive/v3/files?" + urlencode(params)
                )
                files = page.get("files", [])
                if not isinstance(files, list):
                    raise ConnectorError("invalid Drive files response")
                for f in files:
                    if f.get("mimeType") == "application/vnd.google-apps.folder":
                        queue.append(_opaque(f.get("id")))
                    else:
                        metadata.append(f)
                        selected.add(_opaque(f.get("id")))
                    if len(metadata) > self.limits.max_items:
                        raise ConnectorError("provider item limit exceeded")
                token = page.get("nextPageToken")
                if not token:
                    break
        records = [
            {
                "source_key": self.provider,
                "external_id": file_id,
                "revision": "deleted-or-missing",
                "content": b"",
                "mime_type": "application/octet-stream",
                "title": file_id,
                "url": None,
                "modified_at": None,
                "acl": [self.principal],
                "deleted": True,
                "metadata": {"access": "missing"},
            }
            for file_id in missing_ids
        ]
        for f in metadata:
            if (
                f.get("id") not in selected
                or f.get("mimeType") == "application/vnd.google-apps.folder"
            ):
                continue
            if f.get("capabilities", {}).get("canDownload") is False:
                records.append(
                    {
                        "source_key": self.provider,
                        "external_id": f["id"],
                        "revision": "download-revoked",
                        "content": b"",
                        "mime_type": f.get("mimeType", "application/octet-stream"),
                        "title": f.get("name", f["id"]),
                        "url": f.get("webViewLink"),
                        "modified_at": f.get("modifiedTime"),
                        "acl": [self.principal],
                        "deleted": True,
                        "metadata": {"access": "download-revoked"},
                    }
                )
                continue
            try:
                records.append(self._drive_file(f, export_mime))
            except ConnectorError as exc:
                if exc.status != 404:
                    raise
                records.append(
                    {
                        "source_key": self.provider,
                        "external_id": f["id"],
                        "revision": "deleted-or-missing",
                        "content": b"",
                        "mime_type": f.get("mimeType", "application/octet-stream"),
                        "title": f.get("name", f["id"]),
                        "url": f.get("webViewLink"),
                        "modified_at": f.get("modifiedTime"),
                        "acl": [self.principal],
                        "deleted": True,
                        "metadata": {"access": "missing"},
                    }
                )
        return records

    def _drive_file(self, f, export_mime):
        fid = _opaque(f.get("id"))
        mt = f.get("mimeType", "application/octet-stream")
        if mt.startswith("application/vnd.google-apps."):
            data, _ = self._request(
                f"https://www.googleapis.com/drive/v3/files/{quote(fid, safe='')}/export?"
                + urlencode({"mimeType": export_mime}),
                headers={"Accept": export_mime},
                max_bytes=self.limits.max_item_bytes,
            )
            content = data
            outmime = export_mime
        else:
            data, _ = self._request(
                f"https://www.googleapis.com/drive/v3/files/{quote(fid, safe='')}?alt=media",
                headers={"Accept": "application/octet-stream"},
                max_bytes=self.limits.max_item_bytes,
            )
            content = data
            outmime = mt
        # Provider identities do not map to Palimpsest principals automatically;
        # retain the connected owner's source grant until an explicit ACL mapper exists.
        grants = [self.principal]
        return {
            "source_key": self.provider,
            "external_id": fid,
            "revision": str(f.get("version") or f.get("modifiedTime") or "unknown"),
            "content": content,
            "mime_type": outmime,
            "title": f.get("name", fid),
            "url": f.get("webViewLink"),
            "modified_at": f.get("modifiedTime"),
            "acl": grants,
            "deleted": False,
            "metadata": {
                "provider_mime_type": mt,
                "md5_checksum": f.get("md5Checksum"),
            },
        }


class OneDriveClient(ProviderClient):
    provider = "onedrive"
    hosts = ("graph.microsoft.com",)

    def __init__(self, token, *, transport=None, limits=None, principal=None):
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 8192
            or "\n" in token
        ):
            raise ConnectorError("server-side provider token required")
        self._token = token
        self.limits = limits or ConnectorLimits()
        self.transport = transport or SafeHTTP(
            self.hosts,
            allowed_host_suffixes=("sharepoint.com", "1drv.com"),
            timeout=self.limits.timeout_seconds,
        )
        self.principal = principal or {
            "agent": self.provider,
            "deployment": self.provider,
        }
        self.bytes_read = 0
        self._started = time.monotonic()

    def browse(self, parent_id="root", *, kind="items"):
        """List bounded direct children for explicit OneDrive selections."""
        if kind not in {"items", "files", "folders"}:
            raise ConnectorError("unsupported OneDrive browse kind")
        parent = _opaque(parent_id)
        base = (
            "https://graph.microsoft.com/v1.0/me/drive/root/children"
            if parent == "root"
            else "https://graph.microsoft.com/v1.0/me/drive/items/"
            + quote(parent, safe="")
            + "/children"
        )
        fields = (
            "id,name,file,folder,package,size,eTag,cTag,webUrl,"
            "lastModifiedDateTime,parentReference,@microsoft.graph.downloadUrl"
        )
        url = base + "?" + urlencode(
            {"$select": fields, "$top": min(self.limits.page_size, 1000)}
        )
        seen_pages = set()
        items = []
        entries_seen = 0
        for _ in range(self.limits.max_pages):
            if not _graph_continuation(url) or url in seen_pages:
                raise ConnectorError("invalid OneDrive page continuation")
            seen_pages.add(url)
            page, _ = self._json(url)
            values = page.get("value") if isinstance(page, dict) else None
            if not isinstance(values, list):
                raise ConnectorError("invalid OneDrive children response")
            for item in values:
                entries_seen += 1
                if entries_seen > self.limits.max_items:
                    raise ConnectorError("OneDrive browse item limit exceeded")
                if not isinstance(item, dict) or "deleted" in item:
                    raise ConnectorError("invalid OneDrive child item")
                item_id = _opaque(item.get("id"))
                name = item.get("name")
                try:
                    name_bytes = len(name.encode("utf-8")) if isinstance(name, str) else 0
                except UnicodeError:
                    name_bytes = 0
                if (
                    not isinstance(name, str)
                    or not name
                    or name_bytes > 1024
                    or any(ord(char) < 32 for char in name)
                ):
                    raise ConnectorError("invalid OneDrive child name")
                is_folder = isinstance(item.get("folder"), dict) or isinstance(
                    item.get("package"), dict
                )
                is_file = isinstance(item.get("file"), dict)
                if is_folder == is_file:
                    raise ConnectorError("invalid OneDrive child type")
                item_kind = "folder" if is_folder else "file"
                if kind == "files" and item_kind != "file":
                    continue
                if kind == "folders" and item_kind != "folder":
                    continue
                items.append(
                    {
                        "id": item_id,
                        "name": name,
                        "kind": item_kind,
                        "mime_type": (
                            item.get("file", {}).get("mimeType")
                            if item_kind == "file"
                            else None
                        ),
                        "modified_at": item.get("lastModifiedDateTime"),
                        "size": item.get("size"),
                    }
                )
                if len(items) > self.limits.max_items:
                    raise ConnectorError("OneDrive browse item limit exceeded")
            next_url = page.get("@odata.nextLink")
            if not next_url:
                return items
            if not isinstance(next_url, str) or not _graph_continuation(next_url):
                raise ConnectorError("OneDrive continuation URL outside approved origin")
            url = next_url
        raise ConnectorError("OneDrive browse page limit exceeded")

    def sync_selected(self, *, file_ids=None, folder_ids=None, delta_token=None):
        """Fetch a complete snapshot limited to the explicitly selected items.

        The optional legacy cursor is accepted for caller compatibility but is not
        consumed: each invocation revalidates the selected files and walks only
        selected folders so that omitted or inaccessible prior files can be
        withdrawn by the normal complete-snapshot reconciliation.
        """
        file_ids = [] if file_ids is None else file_ids
        folder_ids = [] if folder_ids is None else folder_ids
        if not isinstance(file_ids, list) or not isinstance(folder_ids, list):
            raise ConnectorError("invalid OneDrive selection")
        if len(file_ids) + len(folder_ids) > self.limits.max_items:
            raise ConnectorError("provider item limit exceeded")
        if delta_token is not None and (
            not isinstance(delta_token, str) or len(delta_token) > 8192
        ):
            raise ConnectorError("invalid OneDrive selection cursor")
        files = list(dict.fromkeys(_opaque(item) for item in file_ids))
        folders = list(dict.fromkeys(_opaque(item) for item in folder_ids))
        if not files and not folders:
            raise ConnectorError("select OneDrive files or folders before syncing")
        if len(files) + len(folders) > self.limits.max_items:
            raise ConnectorError("provider item limit exceeded")

        fields = (
            "id,name,file,folder,package,size,eTag,cTag,webUrl,"
            "lastModifiedDateTime,parentReference,@microsoft.graph.downloadUrl"
        )
        records = []
        entries_seen = len(files) + len(folders)
        downloaded_ids = set()

        def get_item(item_id):
            url = (
                "https://graph.microsoft.com/v1.0/me/drive/items/"
                + quote(item_id, safe="")
                + "?"
                + urlencode({"$select": fields})
            )
            try:
                item, _ = self._json(url)
            except ConnectorError as exc:
                if exc.status == 404:
                    return None
                raise
            if not isinstance(item, dict) or "deleted" in item:
                return None
            if _opaque(item.get("id")) != item_id:
                raise ConnectorError("OneDrive item identity changed")
            return item

        for file_id in files:
            if file_id in downloaded_ids:
                continue
            downloaded_ids.add(file_id)
            item = get_item(file_id)
            if item is None:
                continue
            if not isinstance(item.get("file"), dict) or isinstance(
                item.get("folder"), dict
            ):
                raise ConnectorError("selected OneDrive file is not a file")
            try:
                records.append(self._download_item(item))
            except ConnectorError as exc:
                if exc.status != 404:
                    raise
                records.append(self._deleted_record(file_id, item.get("name", file_id)))

        queue = list(folders)
        visited = set()
        page_count = 0
        while queue:
            folder_id = queue.pop(0)
            if folder_id in visited:
                continue
            visited.add(folder_id)
            folder = get_item(folder_id)
            if folder is None:
                continue
            if not (
                isinstance(folder.get("folder"), dict)
                or isinstance(folder.get("package"), dict)
            ):
                raise ConnectorError("selected OneDrive item is not a folder")
            url = (
                "https://graph.microsoft.com/v1.0/me/drive/items/"
                + quote(folder_id, safe="")
                + "/children?"
                + urlencode(
                    {"$select": fields,
                     "$top": min(self.limits.page_size, 1000)}
                )
            )
            seen_pages = set()
            while True:
                page_count += 1
                if page_count > self.limits.max_pages:
                    raise ConnectorError("OneDrive selected folder page limit exceeded")
                if not _graph_continuation(url) or url in seen_pages:
                    raise ConnectorError("invalid OneDrive page continuation")
                seen_pages.add(url)
                page, _ = self._json(url)
                values = page.get("value") if isinstance(page, dict) else None
                if not isinstance(values, list):
                    raise ConnectorError("invalid OneDrive children response")
                for item in values:
                    entries_seen += 1
                    if entries_seen > self.limits.max_items or not isinstance(item, dict):
                        raise ConnectorError("provider item limit exceeded")
                    if "deleted" in item:
                        continue
                    item_id = _opaque(item.get("id"))
                    is_folder = isinstance(item.get("folder"), dict) or isinstance(
                        item.get("package"), dict
                    )
                    is_file = isinstance(item.get("file"), dict)
                    if is_folder == is_file:
                        raise ConnectorError("invalid OneDrive child type")
                    if is_folder:
                        queue.append(item_id)
                        if len(queue) + len(visited) > self.limits.max_items:
                            raise ConnectorError("provider item limit exceeded")
                        continue
                    if item_id in downloaded_ids:
                        continue
                    downloaded_ids.add(item_id)
                    try:
                        records.append(self._download_item(item))
                    except ConnectorError as exc:
                        if exc.status != 404:
                            raise
                        records.append(self._deleted_record(item_id, item.get("name", item_id)))
                    if len(records) > self.limits.max_items:
                        raise ConnectorError("provider item limit exceeded")
                next_url = page.get("@odata.nextLink")
                if not next_url:
                    break
                if not isinstance(next_url, str) or not _graph_continuation(next_url):
                    raise ConnectorError("OneDrive continuation URL outside approved origin")
                url = next_url
        if len(records) > self.limits.max_items:
            raise ConnectorError("provider item limit exceeded")
        return {"records": records, "delta_token": None, "complete": True}

    def sync(
        self,
        *,
        selected_ids,
        delta_url="https://graph.microsoft.com/v1.0/me/drive/root/delta",
        delta_token=None,
    ):
        if (
            not isinstance(selected_ids, list)
            or not selected_ids
            or len(selected_ids) > self.limits.max_items
        ):
            raise ConnectorError("select OneDrive files before syncing")
        selected = {_opaque(item) for item in selected_ids}
        url = delta_url
        if delta_token:
            if not _graph_continuation(delta_token):
                raise ConnectorError("invalid OneDrive delta token URL")
            url = delta_token
        all_items = []
        next_delta = None
        for _ in range(self.limits.max_pages):
            if not _graph_continuation(url):
                raise ConnectorError(
                    "OneDrive continuation URL outside approved origin"
                )
            page, _ = self._json(url)
            items = page.get("value", [])
            if not isinstance(items, list):
                raise ConnectorError("invalid OneDrive delta response")
            all_items.extend(items)
            if len(all_items) > self.limits.max_items:
                raise ConnectorError("provider item limit exceeded")
            url = page.get("@odata.nextLink")
            if url:
                continue
            next_delta = page.get("@odata.deltaLink")
            break
        else:
            raise ConnectorError("OneDrive page limit exceeded")
        if next_delta and not _graph_continuation(next_delta):
            raise ConnectorError("OneDrive delta cursor outside approved origin")
        records = []
        seen = set()
        for item in all_items:
            fid = _opaque(item.get("id"))
            deleted = "deleted" in item
            if fid not in selected:
                continue
            seen.add(fid)
            if deleted:
                records.append(
                    {
                        "source_key": self.provider,
                        "external_id": fid,
                        "revision": str(
                            item.get("eTag") or item.get("cTag") or "deleted"
                        ),
                        "content": b"",
                        "mime_type": "application/octet-stream",
                        "title": item.get("name", fid),
                        "url": item.get("webUrl"),
                        "modified_at": item.get("lastModifiedDateTime"),
                        "acl": [self.principal],
                        "deleted": True,
                        "metadata": {
                            "drive_id": item.get("parentReference", {}).get("driveId")
                        },
                    }
                )
                continue
            try:
                records.append(self._download_item(item))
            except ConnectorError as exc:
                if exc.status != 404:
                    raise
                records.append(self._deleted_record(fid, item.get("name", fid)))
        # Delta tells us which items changed, but it is not an authorization
        # oracle for unchanged selected files. Re-fetch selected IDs each run so
        # a permission loss withdraws old text instead of leaving it retrievable.
        for fid in selected - seen:
            try:
                item, _ = self._json(
                    "https://graph.microsoft.com/v1.0/me/drive/items/"
                    + quote(fid, safe="")
                    + "?"
                    + urlencode(
                        {
                            "$select": "id,name,eTag,cTag,size,file,parentReference,webUrl,lastModifiedDateTime,@microsoft.graph.downloadUrl"
                        }
                    )
                )
                records.append(self._download_item(item))
            except ConnectorError as exc:
                if exc.status != 404:
                    raise
                records.append(self._deleted_record(fid, fid))
        return {"records": records, "delta_token": next_delta}

    def _deleted_record(self, fid, title):
        return {
            "source_key": self.provider,
            "external_id": fid,
            "revision": "deleted-or-missing",
            "content": b"",
            "mime_type": "application/octet-stream",
            "title": title,
            "url": None,
            "modified_at": None,
            "acl": [self.principal],
            "deleted": True,
            "metadata": {"access": "missing"},
        }

    def _download_item(self, item):
        fid = _opaque(item.get("id"))
        download = item.get("@microsoft.graph.downloadUrl")
        if not isinstance(item.get("file"), dict):
            raise ConnectorError("selected OneDrive item is not a file")
        if not download:
            raise ConnectorError("OneDrive content download URL unavailable")
        parsed = urlparse(download)
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or not any(
                host.endswith("." + suffix) for suffix in ("sharepoint.com", "1drv.com")
            )
            or parsed.username
            or parsed.password
        ):
            raise ConnectorError(
                "OneDrive download URL outside approved Microsoft content origins"
            )
        # Graph download URLs are short-lived and preauthenticated; never send
        # the Graph bearer token to this content host.
        status, _, data = self.transport(
            "GET",
            download,
            {"Accept": "application/octet-stream"},
            None,
            self.limits.max_item_bytes,
        )
        if status < 200 or status >= 300:
            raise ConnectorError(
                f"provider request failed with HTTP {status}", status=status
            )
        self.bytes_read += len(data)
        if self.bytes_read > self.limits.max_bytes:
            raise ConnectorError("provider sync byte limit exceeded")
        drive = item.get("parentReference", {}).get("driveId")
        return {
            "source_key": self.provider,
            "external_id": fid,
            "revision": str(item.get("eTag") or item.get("cTag") or "unknown"),
            "content": data,
            "mime_type": item.get("file", {}).get(
                "mimeType", "application/octet-stream"
            ),
            "title": item.get("name", fid),
            "url": item.get("webUrl"),
            "modified_at": item.get("lastModifiedDateTime"),
            "acl": [self.principal],
            "deleted": False,
            "metadata": {"drive_id": drive, "size": item.get("size")},
        }


class GitHubClient(ProviderClient):
    provider = "github"
    hosts = ("api.github.com",)

    def repositories(self):
        rows = []
        for page in range(1, self.limits.max_pages + 1):
            data, headers = self._json(
                "https://api.github.com/user/repos?"
                + urlencode(
                    {
                        "per_page": min(self.limits.page_size, 100),
                        "page": page,
                        "sort": "updated",
                        "direction": "desc",
                    }
                ),
                headers={"X-GitHub-Api-Version": "2022-11-28"},
            )
            if not isinstance(data, list):
                raise ConnectorError("invalid GitHub repository list")
            rows.extend(data)
            if len(rows) > self.limits.max_items:
                raise ConnectorError("provider item limit exceeded")
            if len(data) < min(
                self.limits.page_size, 100
            ) or 'rel="next"' not in headers.get("Link", ""):
                return rows
        raise ConnectorError("GitHub repository page limit exceeded")

    def branches(self, owner, repo):
        owner = _opaque(owner)
        repo = _opaque(repo)
        rows = []
        base = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/branches"
        for page in range(1, self.limits.max_pages + 1):
            data, headers = self._json(
                base
                + "?"
                + urlencode(
                    {"per_page": min(self.limits.page_size, 100), "page": page}
                ),
                headers={"X-GitHub-Api-Version": "2022-11-28"},
            )
            if not isinstance(data, list):
                raise ConnectorError("invalid GitHub branch list")
            rows.extend(data)
            if len(rows) > self.limits.max_items:
                raise ConnectorError("provider item limit exceeded")
            if len(data) < min(
                self.limits.page_size, 100
            ) or 'rel="next"' not in headers.get("Link", ""):
                return rows
        raise ConnectorError("GitHub branch page limit exceeded")

    def repository_scope(self, owner, repo, ref):
        """Return current server-verified repository and branch identities."""
        owner = _opaque(owner)
        repo = _opaque(repo)
        ref = _opaque(ref)
        base = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        metadata, _ = self._json(base, headers={"X-GitHub-Api-Version": "2022-11-28"})
        branch, _ = self._json(
            base + "/branches/" + quote(ref, safe=""),
            headers={"X-GitHub-Api-Version": "2022-11-28"},
        )
        full_name = metadata.get("full_name") if isinstance(metadata, dict) else None
        default_branch = metadata.get("default_branch") if isinstance(metadata, dict) else None
        sha = branch.get("commit", {}).get("sha") if isinstance(branch, dict) else None
        if full_name != f"{owner}/{repo}" or not isinstance(default_branch, str) or not default_branch:
            raise ConnectorError("invalid GitHub repository scope metadata")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise ConnectorError("invalid GitHub branch identity")
        parent = metadata.get("parent") if isinstance(metadata.get("parent"), dict) else {}
        return {
            "host": "github.com",
            "owner": owner,
            "repository": f"{owner}/{repo}",
            "repository_url": f"https://github.com/{quote(owner, safe='')}/{quote(repo, safe='')}",
            "is_fork": metadata.get("fork") if type(metadata.get("fork")) is bool else None,
            "upstream": parent.get("full_name") if isinstance(parent.get("full_name"), str) else None,
            "default_branch": default_branch,
            "ref": ref,
            "revision_id": sha,
        }

    def repository(
        self,
        owner,
        repo,
        *,
        ref,
        indexed_commit=None,
        event_truncated=False,
        path_identities=None,
    ):
        owner = _opaque(owner)
        repo = _opaque(repo)
        ref = _opaque(ref)
        base = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        meta, _ = self._json(base, headers={"X-GitHub-Api-Version": "2022-11-28"})
        branch, _ = self._json(
            base + "/commits/" + quote(ref, safe=""),
            headers={"X-GitHub-Api-Version": "2022-11-28"},
        )
        target = branch.get("sha")
        if not isinstance(target, str) or not re.fullmatch(r"[0-9a-f]{40,64}", target):
            raise ConnectorError("invalid GitHub commit identity")
        path_identities = path_identities or {}
        if indexed_commit:
            comparison, _ = self._json(
                base
                + "/compare/"
                + quote(_opaque(indexed_commit), safe="")
                + "..."
                + target,
                headers={"X-GitHub-Api-Version": "2022-11-28"},
            )
            entries = comparison.get("files", [])
            if not isinstance(entries, list) or len(entries) >= 300:
                raise ConnectorError(
                    "GitHub compare file limit reached; request full reconciliation"
                )
        else:
            tree, _ = self._json(
                base + "/git/trees/" + target + "?recursive=1",
                headers={"X-GitHub-Api-Version": "2022-11-28"},
            )
            if tree.get("truncated"):
                raise ConnectorError(
                    "GitHub tree was truncated; request reconciliation"
                )
            entries = tree.get("tree", [])
        if len(entries) > self.limits.max_items:
            raise ConnectorError("provider item limit exceeded")
        files = []
        skipped_items = 0
        withdrawn_skipped_items = 0
        skipped_item_details = []

        def skip_changed(old_path, path, reason):
            nonlocal skipped_items, withdrawn_skipped_items
            skipped_items += 1
            _append_refresh_skip(skipped_item_details, path or old_path, reason)
            if delta and old_path in path_identities:
                files.append(
                    _repo_tombstone(
                        self.provider,
                        self.principal,
                        path_identities[old_path],
                        old_path,
                        target,
                        reason,
                    )
                )
                withdrawn_skipped_items += 1

        for entry in entries:
            delta = "status" in entry
            path = entry.get("filename") if delta else entry.get("path")
            if not path:
                skipped_items += 1
                _append_refresh_skip(skipped_item_details, None, "missing-path")
                continue
            status = entry.get("status", "added") if delta else "added"
            prior = entry.get("previous_filename", path)
            if status == "removed":
                files.append(
                    _repo_tombstone(
                        self.provider,
                        self.principal,
                        path_identities.get(prior, prior),
                        prior,
                        target,
                        "removed",
                    )
                )
                continue
            if (
                delta and status not in ("added", "modified", "renamed", "changed")
            ) or (not delta and entry.get("type") != "blob"):
                if delta:
                    skip_changed(prior, path, "unsupported-change")
                continue
            if not _safe_repo_path(path):
                skip_changed(prior, path, "excluded-path")
                continue
            size = entry.get("size", 0)
            if type(size) is not int or size < 0 or size > self.limits.max_item_bytes:
                skip_changed(prior, path, "oversize-or-unknown-size")
                continue
            oid = entry.get("sha")
            if not isinstance(oid, str) or not oid:
                skip_changed(prior, path, "missing-blob")
                continue
            data, _ = self._request(
                base + "/git/blobs/" + quote(_opaque(oid), safe=""),
                headers={"X-GitHub-Api-Version": "2022-11-28"},
                max_bytes=(self.limits.max_item_bytes * 4 + 2) // 3 + 65536,
            )
            try:
                raw = json.loads(data)
                content = base64.b64decode(raw["content"], validate=False)
            except Exception:
                raise ConnectorError("invalid GitHub blob response") from None
            if len(content) > self.limits.max_item_bytes:
                skip_changed(prior, path, "oversize-content")
                continue
            if not admitted_utf8_text(content):
                skip_changed(prior, path, "binary-or-invalid-utf8")
                continue
            files.append(
                {
                    "source_key": self.provider,
                    "external_id": path_identities.get(prior, prior),
                    "path": path,
                    "revision": target,
                    "content": content,
                    "mime_type": text_mime(path),
                    "title": path,
                    "previous_path": prior if prior != path else None,
                    "url": f"https://github.com/{owner}/{repo}/blob/{target}/{quote(path, safe='/')}",
                    "modified_at": branch.get("commit", {})
                    .get("committer", {})
                    .get("date"),
                    "acl": [self.principal],
                    "deleted": False,
                    "metadata": {
                        "repo": meta.get("full_name"),
                        "commit": target,
                        "blob_oid": oid,
                        "status": status,
                    },
                }
            )
        return {
            "repository": meta.get("full_name"),
            "target_commit": target,
            "files": files,
            "acl": [self.principal],
            "complete": not bool(indexed_commit),
            "reconciled": bool(event_truncated),
            "skipped_items": skipped_items,
            "withdrawn_skipped_items": withdrawn_skipped_items,
            "skipped_item_details": skipped_item_details,
            "skipped_item_details_truncated": skipped_items > len(skipped_item_details),
        }


class GitLabClient(ProviderClient):
    provider = "gitlab"
    hosts = ("gitlab.com",)

    def projects(self):
        """Return a bounded list of projects the authenticated user can read."""
        out = []
        page = 1
        for _ in range(self.limits.max_pages):
            url = "https://gitlab.com/api/v4/projects?" + urlencode(
                {
                    "membership": "true",
                    "min_access_level": 10,
                    "simple": "true",
                    "per_page": min(self.limits.page_size, 100),
                    "page": page,
                }
            )
            batch, headers = self._json(url)
            if not isinstance(batch, list):
                raise ConnectorError("invalid GitLab projects response")
            for item in batch:
                if not isinstance(item, dict):
                    continue
                pid = item.get("id")
                path = item.get("path_with_namespace")
                if type(pid) is int and pid > 0 and isinstance(path, str) and path:
                    fork = item.get("forked_from_project")
                    out.append(
                        {
                            "id": str(pid),
                            "name": path,
                            "web_url": item.get("web_url") if isinstance(item.get("web_url"), str) else None,
                            "default_branch": item.get("default_branch") if isinstance(item.get("default_branch"), str) else None,
                            "is_fork": (item.get("forked_from_project") is not None) if "forked_from_project" in item else None,
                            "upstream": fork.get("path_with_namespace") if isinstance(fork, dict) and isinstance(fork.get("path_with_namespace"), str) else None,
                        }
                    )
                    if len(out) > self.limits.max_items:
                        raise ConnectorError("provider item limit exceeded")
            next_page = _header(headers, "X-Next-Page")
            if not next_page:
                return out
            if (
                not next_page.isascii()
                or not next_page.isdigit()
                or int(next_page) != page + 1
            ):
                raise ConnectorError("invalid GitLab page cursor")
            page = int(next_page)
        raise ConnectorError("GitLab page limit exceeded")

    def branches(self, project):
        project = _opaque(project)
        base = (
            "https://gitlab.com/api/v4/projects/"
            + quote(project, safe="")
            + "/repository/branches?"
        )
        out = []
        page = 1
        for _ in range(self.limits.max_pages):
            url = base + urlencode(
                {"per_page": min(self.limits.page_size, 100), "page": page}
            )
            batch, headers = self._json(url)
            if not isinstance(batch, list):
                raise ConnectorError("invalid GitLab branches response")
            for item in batch:
                name = item.get("name") if isinstance(item, dict) else None
                if (
                    isinstance(name, str)
                    and name
                    and len(name) <= 512
                    and not any(ord(c) < 32 for c in name)
                ):
                    commit = item.get("commit") if isinstance(item.get("commit"), dict) else {}
                    sha = commit.get("id")
                    out.append(
                        {
                            "name": name,
                            "is_default": item.get("default") if type(item.get("default")) is bool else None,
                            "revision_id": sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40,64}", sha) else None,
                        }
                    )
                    if len(out) > self.limits.max_items:
                        raise ConnectorError("provider item limit exceeded")
            next_page = _header(headers, "X-Next-Page")
            if not next_page:
                return out
            if (
                not next_page.isascii()
                or not next_page.isdigit()
                or int(next_page) != page + 1
            ):
                raise ConnectorError("invalid GitLab page cursor")
            page = int(next_page)
        raise ConnectorError("GitLab page limit exceeded")

    def repository_scope(self, project, ref):
        """Return current server-verified project and branch identities."""
        project = _opaque(project)
        ref = _opaque(ref)
        base = "https://gitlab.com/api/v4/projects/" + quote(project, safe="")
        metadata, _ = self._json(base)
        branch, _ = self._json(base + "/repository/branches/" + quote(ref, safe=""))
        path = metadata.get("path_with_namespace") if isinstance(metadata, dict) else None
        default_branch = metadata.get("default_branch") if isinstance(metadata, dict) else None
        sha = branch.get("commit", {}).get("id") if isinstance(branch, dict) else None
        if not isinstance(path, str) or not path or not isinstance(default_branch, str) or not default_branch:
            raise ConnectorError("invalid GitLab repository scope metadata")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise ConnectorError("invalid GitLab branch identity")
        fork = metadata.get("forked_from_project") if isinstance(metadata.get("forked_from_project"), dict) else {}
        web_url = metadata.get("web_url")
        if not isinstance(web_url, str) or not web_url.startswith("https://gitlab.com/"):
            raise ConnectorError("invalid GitLab project URL")
        return {
            "host": "gitlab.com",
            "project": project,
            "repository": path,
            "repository_url": web_url,
            "is_fork": (metadata.get("forked_from_project") is not None) if "forked_from_project" in metadata else None,
            "upstream": fork.get("path_with_namespace") if isinstance(fork.get("path_with_namespace"), str) else None,
            "default_branch": default_branch,
            "ref": ref,
            "revision_id": sha,
        }

    def repository(
        self,
        project,
        *,
        ref,
        indexed_commit=None,
        event_truncated=False,
        path_identities=None,
    ):
        project = _opaque(project)
        ref = _opaque(ref)
        base = "https://gitlab.com/api/v4/projects/" + quote(project, safe="")
        meta, _ = self._json(base)
        target_data, _ = self._json(base + "/repository/commits/" + quote(ref, safe=""))
        target = target_data.get("id")
        if not isinstance(target, str) or not re.fullmatch(r"[0-9a-f]{40,64}", target):
            raise ConnectorError("invalid GitLab commit identity")
        path_identities = path_identities or {}
        records = []
        skipped_items = 0
        withdrawn_skipped_items = 0
        skipped_item_details = []

        def skip_changed(old_path, path, reason, delta):
            nonlocal skipped_items, withdrawn_skipped_items
            skipped_items += 1
            _append_refresh_skip(skipped_item_details, path or old_path, reason)
            if delta and old_path in path_identities:
                records.append(
                    _repo_tombstone(
                        self.provider,
                        self.principal,
                        path_identities[old_path],
                        old_path,
                        target,
                        reason,
                    )
                )
                withdrawn_skipped_items += 1

        def content_for_file(path, *, delta, old_path):
            encoded_path = quote(path, safe="")
            url = (
                base
                + "/repository/files/"
                + encoded_path
                + "?"
                + urlencode({"ref": target})
            )
            _, headers = self._request(url, method="HEAD", max_bytes=1024)
            raw_size = _header(headers, "X-Gitlab-Size")
            try:
                size = int(raw_size)
            except (TypeError, ValueError):
                skip_changed(old_path, path, "unknown-size", delta)
                return None, None
            if size < 0 or size > self.limits.max_item_bytes:
                skip_changed(old_path, path, "oversize", delta)
                return None, None
            file, _ = self._json(
                url,
                max_bytes=(self.limits.max_item_bytes * 4 + 2) // 3 + 65536,
            )
            try:
                content = base64.b64decode(file["content"], validate=True)
            except Exception:
                raise ConnectorError("invalid GitLab file response") from None
            if len(content) > self.limits.max_item_bytes:
                skip_changed(old_path, path, "oversize-content", delta)
                return None, None
            if not admitted_utf8_text(content):
                skip_changed(old_path, path, "binary-or-invalid-utf8", delta)
                return None, None
            return content, file

        if indexed_commit:
            comparison, _ = self._json(
                base
                + "/repository/compare?"
                + urlencode(
                    {"from": _opaque(indexed_commit), "to": target, "straight": "true"}
                )
            )
            # GitLab can return an incomplete `diffs` list when a comparison
            # times out. Advancing the saved commit after such a response would
            # make omitted file changes impossible to discover incrementally.
            if not isinstance(comparison, dict) or comparison.get("compare_timeout") is not False:
                raise ConnectorError(
                    "GitLab comparison was incomplete; request full reconciliation"
                )
            diffs = comparison.get("diffs")
            if not isinstance(diffs, list) or len(diffs) >= self.limits.max_items:
                raise ConnectorError(
                    "GitLab diff limit reached; request full reconciliation"
                )
            for change in diffs:
                path = change.get("new_path") or change.get("old_path")
                old_path = change.get("old_path", path)
                if not _safe_repo_path(path):
                    skip_changed(old_path, path, "excluded-path", True)
                    continue
                if change.get("deleted_file"):
                    records.append(
                        _repo_tombstone(
                            self.provider,
                            self.principal,
                            path_identities.get(old_path, old_path),
                            old_path,
                            target,
                            "removed",
                        )
                    )
                    continue
                content, file = content_for_file(path, delta=True, old_path=old_path)
                if content is None:
                    continue
                change_status = (
                    "renamed"
                    if change.get("renamed_file")
                    else "modified"
                    if change.get("modified_file")
                    else "added"
                )
                records.append(
                    {
                        "source_key": self.provider,
                        "external_id": path_identities.get(old_path, old_path),
                        "path": path,
                        "revision": target,
                        "content": content,
                        "mime_type": text_mime(path),
                        "title": path,
                        "previous_path": old_path if old_path != path else None,
                        "url": f"{meta.get('web_url')}/-/blob/{target}/{quote(path, safe='/')}",
                        "modified_at": target_data.get("committed_date"),
                        "acl": [self.principal],
                        "deleted": False,
                        "metadata": {
                            "project": meta.get("path_with_namespace"),
                            "commit": target,
                            "blob_oid": file.get("content_sha256"),
                            "status": change_status,
                        },
                    }
                )
            return {
                "repository": meta.get("path_with_namespace"),
                "target_commit": target,
                "revision": target,
                "files": records,
                "acl": [self.principal],
                "complete": False,
                "reconciled": bool(event_truncated),
                "skipped_items": skipped_items,
                "withdrawn_skipped_items": withdrawn_skipped_items,
                "skipped_item_details": skipped_item_details,
                "skipped_item_details_truncated": skipped_items > len(skipped_item_details),
            }
        page = 1
        for _ in range(self.limits.max_pages):
            url = (
                base
                + "/repository/tree?"
                + urlencode(
                    {
                        "ref": target,
                        "recursive": "true",
                        "per_page": min(self.limits.page_size, 100),
                        "page": page,
                    }
                )
            )
            batch, headers = self._json(url)
            if not isinstance(batch, list):
                raise ConnectorError("invalid GitLab tree response")
            for entry in batch:
                if entry.get("type") != "blob":
                    continue
                path = entry.get("path", "")
                if not _safe_repo_path(path):
                    skipped_items += 1
                    _append_refresh_skip(skipped_item_details, path, "excluded-path")
                    continue
                content, file = content_for_file(path, delta=False, old_path=path)
                if content is None:
                    continue
                records.append(
                    {
                        "source_key": self.provider,
                        "external_id": path,
                        "path": path,
                        "revision": target,
                        "content": content,
                        "mime_type": text_mime(path),
                        "title": path,
                        "url": f"{meta.get('web_url')}/-/blob/{target}/{quote(path, safe='/')}",
                        "modified_at": target_data.get("committed_date"),
                        "acl": [self.principal],
                        "deleted": False,
                        "metadata": {
                            "project": meta.get("path_with_namespace"),
                            "commit": target,
                            "blob_oid": file.get("content_sha256"),
                        },
                    }
                )
                if len(records) > self.limits.max_items:
                    raise ConnectorError("provider item limit exceeded")
            next_page = headers.get("X-Next-Page")
            if not next_page:
                return {
                    "repository": meta.get("path_with_namespace"),
                    "target_commit": target,
                    "revision": target,
                    "files": records,
                    "acl": [self.principal],
                    "complete": True,
                    "reconciled": bool(event_truncated),
                    "skipped_items": skipped_items,
                    "withdrawn_skipped_items": withdrawn_skipped_items,
                    "skipped_item_details": skipped_item_details,
                    "skipped_item_details_truncated": skipped_items > len(skipped_item_details),
                }
            if (
                not next_page.isascii()
                or not next_page.isdigit()
                or int(next_page) != page + 1
            ):
                raise ConnectorError("invalid GitLab page cursor")
            page = int(next_page)
        raise ConnectorError("GitLab page limit exceeded")


def _opaque(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 1024
        or any(ord(c) < 32 for c in value)
    ):
        raise ConnectorError("invalid provider identifier")
    return value


def _graph_continuation(url):
    parsed = urlparse(url) if isinstance(url, str) and len(url) <= 8192 else None
    return bool(
        parsed
        and parsed.scheme == "https"
        and parsed.hostname == "graph.microsoft.com"
        and not parsed.username
        and not parsed.password
        and parsed.path.startswith("/v1.0/")
    )


def _safe_repo_path(path):
    return (
        isinstance(path, str)
        and path
        and len(path.encode()) <= 4096
        and not path.startswith("/")
        and not any(x in ("", ".", "..") for x in path.split("/"))
        and "\\" not in path
        and not is_sensitive_path(path)
    )


def _repo_tombstone(provider, principal, external_id, old_path, target, reason):
    return {
        "source_key": provider,
        "external_id": external_id,
        "path": old_path,
        "revision": target,
        "content": b"",
        "mime_type": text_mime(old_path),
        "title": old_path,
        "url": None,
        "modified_at": None,
        "acl": [principal],
        "deleted": True,
        "metadata": {"commit": target, "excluded": reason},
    }


def _header(headers, name):
    wanted = name.lower()
    return next(
        (value for key, value in headers.items() if key.lower() == wanted), None
    )


def _retry_delay(headers, attempt):
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value:
        try:
            return min(5.0, max(0.0, float(value)))
        except ValueError:
            try:
                return min(
                    5.0,
                    max(0.0, (parsedate_to_datetime(value).timestamp() - time.time())),
                )
            except Exception:
                pass
    return min(0.25 * (2**attempt), 2.0)


class RcloneDocumentConnector:
    """Read documents through an explicitly approved, isolated rclone profile.

    The server passes a vetted config path and profile/remote mapping. This class
    never reads the user's default rclone config and never invokes `config` or
    any command that can mutate remote data.
    """

    def __init__(
        self,
        config_path,
        remote,
        *,
        principal,
        limits=None,
        executable=None,
        timeout_seconds=20,
    ):
        import os
        from pathlib import Path

        config_candidate = Path(config_path).expanduser().absolute()
        if config_candidate.is_symlink():
            raise ConnectorError("approved rclone config must not be a symlink")
        self.config_path = config_candidate.resolve(strict=True)
        if not self.config_path.is_file():
            raise ConnectorError("approved rclone config is not a file")
        config_info = self.config_path.stat()
        if os.name == "posix" and (
            config_info.st_mode & 0o077 or config_info.st_uid != os.geteuid()
        ):
            raise ConnectorError(
                "authorized rclone config must be private to its owner"
            )
        if not isinstance(remote, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,64}", remote
        ):
            raise ConnectorError("invalid approved rclone remote")
        if not isinstance(principal, dict) or not principal:
            raise ConnectorError("private source principal required")
        self.remote = remote
        self.principal = principal
        self.limits = limits or ConnectorLimits()
        self.executable = rclone_executable(executable)
        self.timeout_seconds = timeout_seconds
        self.provider = "rclone"

    def browse(self, selected_path=""):
        """List one directory level; callers persist opaque selection handles."""
        import json

        root = selected_path.strip("/")
        if root and (
            root.startswith("-")
            or ".." in root.split("/")
            or "\\" in root
            or "\x00" in root
            or len(root.encode("utf-8")) > 4096
        ):
            raise ConnectorError("invalid selected remote path")
        listing = self._run(
            [
                "lsjson",
                "--max-depth",
                "1",
                "--config",
                str(self.config_path),
                self.remote + ":" + root,
            ],
            self.limits.max_bytes,
        )
        try:
            entries = json.loads(listing.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ConnectorError("invalid rclone listing") from None
        if not isinstance(entries, list) or len(entries) > self.limits.max_items:
            raise ConnectorError("provider item limit exceeded")
        items = []
        for entry in entries:
            rel = entry.get("Path") if isinstance(entry, dict) else None
            if not _safe_repo_path(rel):
                continue
            path = root + "/" + rel if root else rel
            is_dir = entry.get("IsDir") is True
            size = entry.get("Size")
            if type(size) is not int or size < 0 or size > self.limits.max_item_bytes:
                size = None
            items.append(
                {
                    "path": path,
                    "name": rel.rsplit("/", 1)[-1],
                    "kind": "folder" if is_dir else "file",
                    "size": size if not is_dir else None,
                }
            )
        return items

    def sync(self, selected_path="", *, selected_kind="folder"):
        import json
        import mimetypes
        import time

        root = selected_path.strip("/")
        if root and (
            root.startswith("-")
            or ".." in root.split("/")
            or "\\" in root
            or "\x00" in root
            or len(root.encode("utf-8")) > 4096
        ):
            raise ConnectorError("invalid selected remote path")
        remote_path = self.remote + ":" + root
        deadline = time.monotonic() + self.limits.max_sync_seconds
        if selected_kind not in {"folder", "file"}:
            raise ConnectorError("invalid selected remote item")
        listing_args = ["lsjson", "--hash", "--config", str(self.config_path)]
        if selected_kind == "folder":
            listing_args[1:1] = ["--recursive", "--files-only"]
        else:
            listing_args.insert(1, "--files-only")
        listing = self._run(
            [*listing_args, remote_path],
            self.limits.max_bytes,
            deadline=deadline,
        )
        try:
            entries = json.loads(listing.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ConnectorError("invalid rclone listing") from None
        if not isinstance(entries, list) or len(entries) > self.limits.max_items:
            raise ConnectorError("provider item limit exceeded")
        records = []
        total = 0
        skipped_items = 0
        skipped_item_details = []
        for entry in entries:
            rel = entry.get("Path")
            if not _safe_repo_path(rel) or entry.get("IsDir"):
                continue
            size = entry.get("Size")
            size_unknown = size is None or (type(size) is int and size < 0)
            if not size_unknown and (
                type(size) is not int or size > self.limits.max_item_bytes
            ):
                skipped_items += 1
                _append_refresh_skip(skipped_item_details, rel, "oversize")
                continue
            content = self._run(
                [
                    "cat",
                    "--config",
                    str(self.config_path),
                    remote_path
                    if selected_kind == "file"
                    else remote_path.rstrip("/") + "/" + rel,
                ],
                self.limits.max_item_bytes,
                deadline=deadline,
            )
            total += len(content)
            if total > self.limits.max_bytes:
                raise ConnectorError("provider sync byte limit exceeded")
            mime_type = mimetypes.guess_type(rel)[0] or "text/plain"
            if b"\x00" in content and not _is_supported_binary_document(
                rel, mime_type, content
            ):
                skipped_items += 1
                _append_refresh_skip(skipped_item_details, rel, "unsupported-format")
                continue
            external_id = (
                root
                if selected_kind == "file"
                else (root.rstrip("/") + "/" if root else "") + rel
            )
            records.append(
                {
                    "source_key": self.remote,
                    "external_id": external_id,
                    "path": external_id,
                    "revision": str(
                        entry.get("Hashes", {}).get("SHA-256")
                        or entry.get("Hashes", {}).get("MD5")
                        or entry.get("ModTime")
                        or "unknown"
                    ),
                    "content": content,
                    "mime_type": mime_type,
                    "title": rel,
                    "url": None,
                    "modified_at": entry.get("ModTime"),
                    "acl": [self.principal],
                    "deleted": False,
                    "metadata": {
                        "remote": self.remote,
                        "size": len(content),
                        "hashes": entry.get("Hashes", {}),
                    },
                }
            )
        return {
            "records": records,
            "revision": max((r["revision"] for r in records), default="empty"),
            # The folder listing completed. Known files excluded by the
            # supported-format/size policy are authoritative exclusions, so
            # they must not keep deleted prior documents active.
            "partial": False,
            "complete": True,
            "skipped_items": skipped_items,
            "skipped_item_details": skipped_item_details,
            "skipped_item_details_truncated": skipped_items > len(skipped_item_details),
        }

    def _run(self, args, max_output, *, deadline=None):
        import os
        import selectors
        import signal
        import subprocess
        import time

        argv = [self.executable, *args]
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("RCLONE_")
        }
        env.update(
            {
                "RCLONE_CONFIG": str(self.config_path),
                "RCLONE_ASK_PASSWORD": "false",
                "RCLONE_AUTO_CONFIRM": "false",
            }
        )
        try:
            child = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
        except OSError:
            raise ConnectorError("rclone executable unavailable") from None
        deadline = min(
            deadline or (time.monotonic() + self.timeout_seconds),
            time.monotonic() + self.timeout_seconds,
        )
        chunks = []
        size = 0
        completed = False
        try:
            with selectors.DefaultSelector() as sel:
                fd = child.stdout.fileno()
                os.set_blocking(fd, False)
                sel.register(fd, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ConnectorError("rclone operation deadline exceeded")
                    if not sel.select(remaining):
                        raise ConnectorError("rclone operation deadline exceeded")
                    try:
                        block = os.read(fd, min(65536, max_output - size + 1))
                    except BlockingIOError:
                        continue
                    if not block:
                        break
                    size += len(block)
                    if size > max_output:
                        raise ConnectorError("rclone response byte limit exceeded")
                    chunks.append(block)
            try:
                status = child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ConnectorError("rclone operation deadline exceeded") from None
            if status:
                raise ConnectorError("rclone read operation failed")
            completed = True
            return b"".join(chunks)
        finally:
            if not completed:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            child.wait()
            child.stdout.close()
