""".dat attachments uploaded to CloudMR storage instead of Open WebUI.

Flow (all through the existing CloudMR multipart upload API):
  1. initiate  - the adapter calls POST /api/upload_initiate with the user's
                 own CloudMR ID token. CloudMR registers the data record and
                 returns presigned part URLs. The adapter keeps the S3 key,
                 S3 upload ID and data ID; the browser gets an opaque handle
                 and the part URLs only.
  2. parts     - the browser PUTs each 10 MiB part straight to S3.
  3. complete  - the adapter calls POST /api/upload_finalize with the key and
                 upload ID it stored (never values from the browser), then
                 confirms through GET /api/data that the record exists and is
                 owned by the same CloudMR user.
  4. attach    - before a chat message is sent, the browser binds finalized
                 handles to that user message ID. The chat API (main.py) reads
                 them back for that message only and gives Brain the CloudMR
                 data IDs (context.selectedFileIds) and the file names.

Ownership rules
  * Every record is bound to the Open WebUI user who created it AND to the
    CloudMR identity (Cognito sub, custom:userId) linked at that moment. A
    different Open WebUI user gets "not found"; the same user after linking a
    different CloudMR account gets "identity changed". Nothing is reusable
    across accounts.
  * CloudMR's answer is checked too: the data record's user_id and the S3
    key prefix must name the linked CloudMR user. (The shared finalize Lambda
    does not check that the key belongs to the caller, so the adapter never
    lets the browser choose it.)

Local-prototype limits, like session_manager.py: in-memory only (a restart
forgets handles; files already in CloudMR stay there), one process.
Nothing here deletes CloudMR data: a cancelled or failed upload leaves the
data record CloudMR created at initiate (the API has no abort endpoint).
"""

import json
import math
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from threading import RLock
from typing import Callable
from urllib.parse import urlsplit


# Same part size as functions/multipart_uploads/handler.py (initiate).
PART_SIZE = 10 * 1024 * 1024
DEFAULT_MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024    # presigned part URLs live 1 h
ALLOWED_EXTENSIONS = (".dat",)
DEFAULT_CLOUDAPP_NAME = "MR Optimum"

RECORD_TTL_SECONDS = 24 * 60 * 60
MAX_RECORDS_PER_USER = 100
MAX_RECORDS_TOTAL = 10_000
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_BINDINGS_TOTAL = 20_000

# Letters, digits, space and . _ ( ) + - ; must start with a letter or digit.
# Keeps names safe inside S3 keys, Brain prompts and HTML.
_FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+\-]{0,195}")
_MD5_RE = re.compile(r"[0-9a-f]{32}")
_ETAG_RE = re.compile(r'"?([0-9a-fA-F]{32})"?')
_HANDLE_RE = re.compile(r"[A-Za-z0-9_-]{32}")        # secrets.token_urlsafe(24)
_MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")


class UploadError(Exception):
    """A refusal with a fixed, user-safe code and message (never backend text)."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.message = message
        self.status = status


def is_dat_filename(name) -> bool:
    return isinstance(name, str) and name.lower().endswith(ALLOWED_EXTENSIONS)


def validate_filename(name) -> str:
    if not isinstance(name, str) or not is_dat_filename(name):
        raise UploadError("unsupported_file_type", "Only .dat files can be uploaded to CloudMR.")
    if not _FILENAME_RE.fullmatch(name) or name.lower() == ".dat" or ".." in name:
        raise UploadError(
            "invalid_filename",
            "The file name may use letters, digits, spaces and . _ ( ) + - only "
            "(at most 196 characters). Please rename the file and try again.",
        )
    return name


def validate_size(size, max_bytes: int) -> int:
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise UploadError("invalid_size", "The file is empty or its size is invalid.")
    if size > max_bytes:
        raise UploadError(
            "file_too_large",
            f"The file is too large for upload from chat (at most {max_bytes // (1024 * 1024)} MB).",
            413,
        )
    return size


def validate_md5(value) -> str:
    if not isinstance(value, str) or not _MD5_RE.fullmatch(value):
        raise UploadError("invalid_md5", "The file checksum is missing or invalid.")
    return value


def validate_handle(value) -> str:
    if not isinstance(value, str) or not _HANDLE_RE.fullmatch(value):
        raise UploadError("upload_not_found", "This upload was not found.", 404)
    return value


def validate_message_id(value) -> str | None:
    if isinstance(value, str) and _MESSAGE_ID_RE.fullmatch(value):
        return value
    return None


def part_count_for(size: int) -> int:
    return math.ceil(size / float(PART_SIZE))


def normalize_parts(parts, expected_count: int) -> list[dict]:
    """Exactly parts 1..N, each once, with an S3 part ETag (quoted MD5 hex)."""
    if not isinstance(parts, list) or len(parts) != expected_count:
        raise UploadError("invalid_parts", "The uploaded parts do not match this upload.")
    seen: dict[int, str] = {}
    for part in parts:
        if not isinstance(part, dict):
            raise UploadError("invalid_parts", "The uploaded parts do not match this upload.")
        number, etag = part.get("partNumber"), part.get("etag")
        match = _ETAG_RE.fullmatch(etag) if isinstance(etag, str) else None
        if (
            isinstance(number, bool) or not isinstance(number, int)
            or not 1 <= number <= expected_count or number in seen or match is None
        ):
            raise UploadError("invalid_parts", "The uploaded parts do not match this upload.")
        seen[number] = f'"{match.group(1).lower()}"'
    return [{"partNumber": n, "etag": seen[n]} for n in range(1, expected_count + 1)]


def _is_presigned_s3_url(url) -> bool:
    if not isinstance(url, str) or len(url) > 8192:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https" and "@" not in parts.netloc
        and (host == "s3.amazonaws.com" or host.endswith(".amazonaws.com"))
        and "uploadId=" in parts.query and "partNumber=" in parts.query
    )


@dataclass(frozen=True)
class InitiateResult:
    upload_id: str
    key: str
    data_id: str
    part_urls: tuple[str, ...]


def verify_initiate_response(response, *, cloudmr_user_id: str, cloudapp_name: str,
                             filename: str, size: int) -> InitiateResult:
    """Accept CloudMR's initiate answer only if it is for this user and file."""
    bad = UploadError("cloudmr_bad_response",
                      "CloudMR returned an unexpected answer. Nothing was attached.", 502)
    if not isinstance(response, dict):
        raise bad
    record, upload_id = response.get("response"), response.get("uploadId")
    key, part_urls = response.get("Key"), response.get("partUrls")
    if not isinstance(record, dict) or not isinstance(upload_id, str) \
            or not 1 <= len(upload_id) <= 1024 or not isinstance(key, str):
        raise bad
    try:
        data_id = str(uuid.UUID(str(record.get("id"))))
    except ValueError:
        raise bad from None
    prefix = f"{cloudapp_name}/{cloudmr_user_id}/"
    if (
        record.get("user_id") != cloudmr_user_id          # ownership of the data record
        or not key.startswith(prefix)                      # ownership of the S3 object
        or not key.endswith(f"_{filename}")
        or "/" in key[len(prefix):] or ".." in key
        or record.get("filename") != filename
    ):
        raise UploadError("ownership_mismatch",
                          "CloudMR registered the file for a different account. Nothing was attached.",
                          502)
    if not isinstance(part_urls, list) or len(part_urls) != part_count_for(size) \
            or not all(_is_presigned_s3_url(u) for u in part_urls):
        raise bad
    return InitiateResult(upload_id, key, data_id, tuple(part_urls))


def verify_listed(listing, *, data_id: str, cloudmr_user_id: str, key: str) -> bool:
    """True if GET /api/data lists this data record as the user's own file."""
    if not isinstance(listing, list):
        return False
    for item in listing:
        if isinstance(item, dict) and item.get("id") == data_id:
            if item.get("user_id") != cloudmr_user_id:
                return False
            location = item.get("location")
            if isinstance(location, str):
                try:
                    location = json.loads(location)
                except ValueError:
                    return False
            return isinstance(location, dict) and location.get("Key") == key
    return False


# ------------------------------------------------------------------- store

INITIATED, COMPLETED, FINALIZED, FAILED, CANCELLED = (
    "initiated", "completed", "finalized", "failed", "cancelled")


@dataclass(repr=False)
class UploadRecord:
    handle: str
    owner: str                      # Open WebUI user ID
    identity: tuple[str, str]       # (Cognito sub, CloudMR custom:userId)
    cloudapp_name: str
    filename: str
    size: int
    md5: str
    part_count: int
    upload_id: str = field(repr=False)
    key: str = field(repr=False)
    data_id: str = ""
    state: str = INITIATED
    created_at: float = 0.0
    updated_at: float = 0.0

    def public(self) -> dict:
        """What the browser may see: never the S3 key or the S3 upload ID."""
        info = {"uploadId": self.handle, "name": self.filename, "size": self.size,
                "state": self.state, "app": self.cloudapp_name}
        if self.state == FINALIZED:
            info["fileId"] = self.data_id
        return info

    def __repr__(self) -> str:
        return f"UploadRecord(handle={self.handle[:6]}..., state={self.state})"


class UploadStore:
    def __init__(self, clock: Callable[[], float] = time.time, ttl: float = RECORD_TTL_SECONDS,
                 max_per_user: int = MAX_RECORDS_PER_USER, max_total: int = MAX_RECORDS_TOTAL):
        self._clock = clock
        self._ttl = ttl
        self._max_per_user = max_per_user
        self._max_total = max_total
        self._records: dict[str, UploadRecord] = {}
        # (owner, user message ID) -> (handles, created_at)
        self._bindings: dict[tuple[str, str], tuple[tuple[str, ...], float]] = {}
        self._lock = RLock()

    def _purge(self, now: float) -> None:
        for handle in [h for h, r in self._records.items() if now - r.updated_at > self._ttl]:
            del self._records[handle]
        for key in [k for k, (_, t) in self._bindings.items() if now - t > self._ttl]:
            del self._bindings[key]

    def create(self, owner: str, identity: tuple[str, str], *, cloudapp_name: str, filename: str,
               size: int, md5: str, result: InitiateResult) -> UploadRecord:
        now = self._clock()
        with self._lock:
            self._purge(now)
            if sum(1 for r in self._records.values() if r.owner == owner) >= self._max_per_user:
                raise UploadError("too_many_uploads",
                                  "Too many uploads in the last 24 hours. Please try again later.", 429)
            if len(self._records) >= self._max_total:
                raise UploadError("too_many_uploads", "The upload service is busy. Please try again later.", 429)
            handle = secrets.token_urlsafe(24)
            record = UploadRecord(
                handle=handle, owner=owner, identity=identity, cloudapp_name=cloudapp_name,
                filename=filename, size=size, md5=md5, part_count=len(result.part_urls),
                upload_id=result.upload_id, key=result.key, data_id=result.data_id,
                created_at=now, updated_at=now,
            )
            self._records[handle] = record
            return record

    def get(self, handle: str, owner: str, identity: tuple[str, str]) -> UploadRecord:
        """The caller's own record, or an error. Another user's handle is 'not found'."""
        validate_handle(handle)
        with self._lock:
            self._purge(self._clock())
            record = self._records.get(handle)
            if record is None or record.owner != owner:
                raise UploadError("upload_not_found", "This upload was not found.", 404)
            if record.identity != identity:
                raise UploadError(
                    "cloudmr_account_changed",
                    "This file was uploaded with a different CloudMR account. Please upload it again.",
                    409,
                )
            return record

    def get_own(self, handle: str, owner: str) -> UploadRecord:
        """The caller's own record regardless of the linked CloudMR account
        (only for cancelling, which changes nothing in CloudMR)."""
        validate_handle(handle)
        with self._lock:
            record = self._records.get(handle)
            if record is None or record.owner != owner:
                raise UploadError("upload_not_found", "This upload was not found.", 404)
            return record

    def set_state(self, record: UploadRecord, state: str, *, expected: tuple[str, ...]) -> None:
        with self._lock:
            if record.state not in expected:
                raise UploadError("invalid_state", f"This upload is already {record.state}.", 409)
            record.state = state
            record.updated_at = self._clock()

    def attach(self, owner: str, identity: tuple[str, str], message_id: str,
               handles: list) -> list[UploadRecord]:
        """Bind finalized uploads to one user message (replaces any earlier binding)."""
        if validate_message_id(message_id) is None:
            raise UploadError("invalid_message_id", "Invalid message ID.")
        if not isinstance(handles, list) or not 1 <= len(handles) <= MAX_ATTACHMENTS_PER_MESSAGE:
            raise UploadError("invalid_attachments",
                              f"Attach between 1 and {MAX_ATTACHMENTS_PER_MESSAGE} CloudMR files per message.")
        records = []
        with self._lock:
            for handle in dict.fromkeys(handles):          # de-duplicate, keep order
                record = self.get(handle, owner, identity)
                if record.state != FINALIZED:
                    raise UploadError("upload_not_finished",
                                      f"{record.filename} has not finished uploading.", 409)
                records.append(record)
            now = self._clock()
            self._purge(now)
            if len(self._bindings) >= MAX_BINDINGS_TOTAL:
                oldest = min(self._bindings, key=lambda k: self._bindings[k][1])
                del self._bindings[oldest]
            self._bindings[(owner, message_id)] = (tuple(r.handle for r in records), now)
        return records

    def attachments_for(self, owner: str, identity: tuple[str, str],
                        message_id: str | None) -> list[UploadRecord]:
        """Finalized uploads bound to this message, re-checked against the
        CURRENT identity; anything else is silently left out."""
        if validate_message_id(message_id) is None:
            return []
        with self._lock:
            self._purge(self._clock())
            binding = self._bindings.get((owner, message_id))
            if binding is None:
                return []
            out = []
            for handle in binding[0]:
                record = self._records.get(handle)
                if (record is not None and record.owner == owner and record.identity == identity
                        and record.state == FINALIZED):
                    out.append(record)
            return out

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)


def describe_attachments(records: list[UploadRecord]) -> str:
    """The note Brain receives with the user's message (names are pre-validated)."""
    lines = ["[CloudMR files attached to this message. They are uploaded to the user's "
             "CloudMR storage and can be used as input files:]"]
    for r in records:
        lines.append(f"- {r.filename} (CloudMR file ID {r.data_id}, app {r.cloudapp_name}, "
                     f"{r.size / (1024 * 1024):.1f} MB)")
    return "\n".join(lines)
