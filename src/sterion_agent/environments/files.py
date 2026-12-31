"""Bounded, descriptor-relative UTF-8 file actions for the enterprise workspace."""

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from sterion_agent.environments.policy import (
    FILE_OPERATIONS,
    CommandPolicyError,
    _unique_keys,
    file_operation_allowed,
    validate_workspace_mount,
    workspace_root,
)
from sterion_agent.utils.audit import audit_event, correlation_id
from sterion_agent.utils.security import is_sensitive_name, redact

FILE_PREFIX = "sterion-file "
_MAX_FILE_BYTES = 128 * 1024
_MAX_COMMAND_CHARS = 1024 * 1024
_MAX_READ_CHARS = 8000
_FIELDS = {
    "read": ({"operation", "path"}, {"start_line", "end_line"}),
    "create": ({"operation", "path", "content"}, set()),
    "replace": ({"operation", "path", "old_text", "new_text"}, set()),
    "mkdir": ({"operation", "path"}, set()),
}
_PROTECTED_NAMES = {
    "gradle",
    "mvnw",
    "mvnw.cmd",
    "gradlew",
    "gradlew.bat",
    "jenkinsfile",
    "settings.xml",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}
_PROTECTED_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk"}
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _parse(command: str) -> dict:
    if len(command) > _MAX_COMMAND_CHARS:
        raise CommandPolicyError("File action exceeds the request size limit.")
    try:
        data = json.loads(command[len(FILE_PREFIX) :], object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise CommandPolicyError("Invalid file action JSON.") from None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("operation"), str)
        or data["operation"] not in FILE_OPERATIONS
    ):
        raise CommandPolicyError("Unsupported file operation.")
    required, optional = _FIELDS[data["operation"]]
    if not required <= data.keys() <= required | optional:
        raise CommandPolicyError("Invalid file action fields.")
    for key in required:
        if not isinstance(data[key], str):
            raise CommandPolicyError("File action text fields must be strings.")
    for key in optional & data.keys():
        if type(data[key]) is not int or data[key] < 1:
            raise CommandPolicyError("File line ranges must be positive integers.")
    return data


def _path_parts(value: str) -> list[str]:
    # Use only root-relative POSIX paths, not aliases such as /workspace or backslash paths.
    parts = value.split("/")
    if (
        len(value) > 4096
        or "\\" in value
        or ":" in value
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or any(not p or p.startswith(".") or len(p.encode("utf-8")) > 255 for p in parts)
    ):
        raise CommandPolicyError("File action requires a non-hidden workspace-relative path.")
    for part in parts:
        name = part.casefold()
        if (
            name in _PROTECTED_NAMES
            or Path(name).suffix in _PROTECTED_SUFFIXES
            or is_sensitive_name(Path(part).stem)
            or name.startswith(("secret", "credential"))
        ):
            raise CommandPolicyError("Protected file or directory is not accessible through file actions.")
    return parts


@contextmanager
def _parent(root: Path, parts: list[str]):
    # Each lookup is relative to an already-open directory, never through a symlink.
    fd = os.open(root, _DIR_FLAGS)
    try:
        for part in parts[:-1]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _read(fd: int, name: str) -> tuple[str, os.stat_result]:
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_FILE_BYTES:
            raise CommandPolicyError("Only bounded regular files without hard links are supported.")
        with os.fdopen(handle, "rb", closefd=False) as file:
            raw = file.read(_MAX_FILE_BYTES + 1)
        if len(raw) > _MAX_FILE_BYTES or b"\0" in raw:
            raise CommandPolicyError("File is too large or not UTF-8 text.")
        return raw.decode("utf-8"), info
    finally:
        os.close(handle)


def _write(fd: int, name: str, text: str, expected: os.stat_result | None = None) -> None:
    raw = text.encode("utf-8")
    if len(raw) > _MAX_FILE_BYTES or b"\0" in raw:
        raise CommandPolicyError("File content exceeds the limit or is not text.")
    temp = f".sterion-write-{uuid4().hex}"
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(raw)
            file.flush()
            if expected is not None:
                os.fchmod(file.fileno(), stat.S_IMODE(expected.st_mode) & 0o777)
            os.fsync(file.fileno())
        if expected is None:
            # Link publishes complete content atomically and cannot overwrite any existing entry.
            os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        else:
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
                or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns)
                != (expected.st_dev, expected.st_ino, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns)
            ):
                raise CommandPolicyError("File changed during edit; read it again.")
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        # The temporary name disappears on successful replacement.
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass


def _apply(root: Path, data: dict) -> str:
    parts = _path_parts(data["path"])
    operation = data["operation"]
    with _parent(root, parts) as (fd, name):
        if operation == "mkdir":
            os.mkdir(name, mode=0o700, dir_fd=fd)
            return "Directory created."
        if operation == "create":
            _write(fd, name, data["content"])
            return "File created."
        text, info = _read(fd, name)
        if operation == "replace":
            old = data["old_text"]
            first = text.find(old)
            if not old or first < 0 or text.find(old, first + 1) >= 0:
                raise CommandPolicyError("Replacement requires exactly one non-empty matching text fragment.")
            _write(fd, name, text.replace(old, data["new_text"], 1), info)
            return "File edited."
        # Redact the complete file before slicing so multiline credentials cannot leak in a partial read.
        lines = redact(text).splitlines(keepends=True)
        start, end = data.get("start_line", 1), data.get("end_line", max(len(lines), 1))
        if start > end or start > max(len(lines), 1):
            raise CommandPolicyError("Invalid file line range.")
        result = "".join(lines[start - 1 : end])
        if len(result) > _MAX_READ_CHARS:
            raise CommandPolicyError("Read output exceeds the limit; request a smaller line range.")
        return result


def execute_file_action(root: Path, command: str) -> dict:
    correlation = correlation_id()
    audit_event("file.requested", correlation=correlation)
    try:
        data = _parse(command)
        operation = data["operation"]
        if workspace_root() != root:
            raise CommandPolicyError("Approved workspace changed; restart enterprise execution.")
        file_operation_allowed(operation)
        validate_workspace_mount(root)
        audit_event("file.authorized", correlation=correlation, operation=operation)
        output = _apply(root, data)
    except (CommandPolicyError, OSError, UnicodeError) as exc:
        audit_event("file.denied", correlation=correlation)
        return {
            "output": "",
            "returncode": 126,
            "exception_info": str(exc)
            if isinstance(exc, CommandPolicyError)
            else "File action failed; no shell fallback.",
        }
    audit_event("file.finished", correlation=correlation, operation=operation, outcome="completed", returncode=0)
    return {"output": output, "returncode": 0, "exception_info": ""}
