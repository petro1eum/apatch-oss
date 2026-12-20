"""Private, workspace-scoped storage when a runner cannot write its home.

Never search another checkout or follow a path supplied in a receipt. A local
receipt is useful only for the exact source-bound session, with the signing
key supplied independently by the workspace. It is not a global Avatar sync.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

_MAX_BYTES = 1024 * 1024


@contextmanager
def _folder(root: str, *, create: bool) -> Iterator[int]:
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise OSError("private workspace receipts require secure directory handles")
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for name in (".apatch", "governed_work", "contributions"):
            if create and name == "contributions":
                try:
                    os.mkdir(name, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("workspace receipt directory must be private")
        yield directory
    finally:
        os.close(directory)


def _name(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".json"


def _read(directory: int, session_id: str, public: bytes) -> dict[str, Any]:
    from apatch.contribution import verify_event
    from apatch.governed_work import strict_json_loads

    fd = os.open(_name(session_id), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > _MAX_BYTES):
            raise ValueError("invalid private receipt")
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("oversized private receipt")
    value = strict_json_loads(data)
    if (not isinstance(value, dict) or not verify_event(value, public)
            or not isinstance(value.get("session"), dict)
            or value["session"].get("session_id") != session_id
            or value.get("avatar_id") != hashlib.sha256(public).hexdigest()[:32]):
        raise ValueError("workspace contribution signature or session mismatch")
    return value


def load(root: str, session_id: str, public: bytes) -> dict[str, Any] | None:
    try:
        with _folder(root, create=False) as directory:
            return _read(directory, session_id, public)
    except FileNotFoundError:
        return None


def store(root: str, event: dict[str, Any], public: bytes) -> dict[str, Any]:
    """Publish without replacing an earlier receipt, including concurrent retries."""
    from apatch.contribution import verify_event

    session_id = event["session"]["session_id"]
    data = json.dumps(event, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(data) > _MAX_BYTES or not verify_event(event, public):
        raise ValueError("a signed workspace contribution is required")
    with _folder(root, create=True) as directory:
        temporary = "." + secrets.token_hex(16) + ".tmp"
        fd = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, _name(session_id), src_dir_fd=directory,
                        dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary, dir_fd=directory)
        saved = _read(directory, session_id, public)
        if saved.get("event_id") != event["event_id"] or saved["session"] != event["session"]:
            raise ValueError("a different contribution already exists for this session")
        return saved
