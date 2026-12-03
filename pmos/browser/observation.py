"""Private reconnaissance evidence, durable intent, and one instance/page owner."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import pwd
import stat
import tempfile
from urllib.parse import parse_qs, urlsplit


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class EvidenceLog:
    def __init__(self, path):
        self.path = Path(path)

    def append(self, record):
        payload = (json.dumps({"at": timestamp(), **record}, ensure_ascii=False, allow_nan=False) + "\n").encode()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if not written:
                    raise OSError("observation_short_write")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def save_bytes(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".evidence-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def ensure_unblocked(instance):
    path = Path(instance) / "state/block.json"
    if path.exists() or path.is_symlink():
        raise ValueError("observation_block_requires_human_review")


@contextmanager
def observation_owner(instance):
    """All three page commands share this lock; no lock stealing or block clearing."""
    instance = Path(instance)
    instance.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        descriptor = os.open(instance / "observation.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise ValueError("observation_owner_unavailable") from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("observation_page_already_owned") from None
        ensure_unblocked(instance)
        yield
    finally:
        os.close(descriptor)


def _province_lock_directory():
    # Independent of the release, PMOS_DATA, HOME and cwd on this browser host.
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".pmos-browser-owners"


@contextmanager
def province_owner(province, *, create=True):
    directory = _province_lock_directory()
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        raise ValueError("province_owner_stop_evidence_missing") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("province_owner_directory_unsafe")
    flags = os.O_CREAT | os.O_RDWR if create else os.O_RDONLY
    try:
        descriptor = os.open(directory / (province + ".lock"), flags | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        raise ValueError("province_owner_stop_evidence_missing") from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("province_browser_already_owned") from None
        yield
    finally:
        os.close(descriptor)


def shape(value, depth=0):
    """Names and types only. Never stringify a value or retain example values."""
    if depth >= 8:
        return {"type": "nested"}
    if isinstance(value, dict):
        return {"type": "object", "fields": {str(key): shape(item, depth + 1)
                                               for key, item in list(value.items())[:200]}}
    if isinstance(value, list):
        kinds = {}
        for item in value[:100]:
            child = shape(item, depth + 1)
            kinds[json.dumps(child, sort_keys=True)] = child
        return {"type": "array", "items": list(kinds.values())}
    return {"type": "null" if value is None else "boolean" if isinstance(value, bool)
            else "number" if isinstance(value, (int, float)) else "string"}


def request_structure(request):
    parsed = urlsplit(request.url)
    query = {key: {"type": "array", "items": [{"type": "string"}]} for key in parse_qs(parsed.query, keep_blank_values=True)}
    body = request.post_data
    if not body:
        body_shape = {"type": "null"}
    else:
        try:
            body_shape = shape(json.loads(body))
        except (ValueError, TypeError):
            body_shape = ({"type": "object", "fields": {key: {"type": "string"}
                           for key in parse_qs(body, keep_blank_values=True)}} if "=" in body else {"type": "opaque"})
    return {"method": request.method, "path": parsed.path, "query": query, "body": body_shape}
