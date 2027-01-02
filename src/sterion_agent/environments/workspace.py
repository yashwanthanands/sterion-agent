"""Disposable committed Git snapshots and review-only patch export."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from sterion_agent import global_config_dir
from sterion_agent.environments.files import _path_parts
from sterion_agent.environments.policy import CommandPolicyError, validate_workspace_mount, workspace_root
from sterion_agent.utils.audit import audit_event, correlation_id

_MAX_FILES = 10000
_MAX_BYTES = 128 * 1024 * 1024
_GIT = "/usr/bin/git"
_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "LC_ALL": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_CEILING_DIRECTORIES": "/tmp",
}


def _git(cwd: Path, *args: str, data: bytes = b"", codes: tuple[int, ...] = (0,)) -> bytes:
    try:
        result = subprocess.run(
            [
                _GIT,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "protocol.allow=never",
                "-c",
                "core.attributesFile=/dev/null",
                *args,
            ],
            cwd=cwd,
            env=_GIT_ENV,
            input=data,
            capture_output=True,
            timeout=60,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CommandPolicyError("Could not read Git snapshot or generate review patch.") from None
    if result.returncode not in codes or (codes == (1,) and result.stderr):
        raise CommandPolicyError("Git snapshot or review patch operation failed.")
    return result.stdout


def _tracked_path(raw: bytes) -> Path:
    path = raw.decode("utf-8")
    parts = path.split("/")
    if any(not part or part in (".", "..") or part.casefold() == ".git" for part in parts):
        raise CommandPolicyError("Unsupported Git snapshot path.")
    if "\\" in path or ":" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise CommandPolicyError("Unsupported Git snapshot path.")
    return Path(path)


def _snapshot(source: Path, baseline: Path) -> str:
    if Path(_git(source, "rev-parse", "--show-toplevel").decode().rstrip("\n")).resolve() != source:
        raise CommandPolicyError("Enterprise workspace source must be the root of a Git checkout.")
    commit = _git(source, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    entries = []
    total = 0
    for entry in _git(source, "ls-tree", "-rlz", "--full-tree", commit).split(b"\0"):
        if not entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise CommandPolicyError("Git symlinks and submodules are not supported in enterprise snapshots.")
        length = int(size)
        total += length
        if len(entries) >= _MAX_FILES or total > _MAX_BYTES:
            raise CommandPolicyError("Git snapshot exceeds enterprise workspace limits.")
        entries.append((_tracked_path(raw_path), mode, oid, length))
    blobs = _git(source, "cat-file", "--batch", data=b"".join(oid + b"\n" for _, _, oid, _ in entries))
    offset = 0
    for path, mode, oid, length in entries:
        end = blobs.find(b"\n", offset)
        if end < 0 or blobs[offset:end] != b" ".join((oid, b"blob", str(length).encode())):
            raise CommandPolicyError("Git snapshot object validation failed.")
        start = end + 1
        offset = start + length + 1
        if blobs[offset - 1 : offset] != b"\n":
            raise CommandPolicyError("Git snapshot object validation failed.")
        target = baseline / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blobs[start : offset - 1])
        target.chmod(0o755 if mode == b"100755" else 0o644)
    if offset != len(blobs):
        raise CommandPolicyError("Git snapshot object validation failed.")
    return commit


def _manifest(root: Path) -> dict[str, tuple[str, bool]]:
    validate_workspace_mount(root)
    result = {}
    total = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            _tracked_path(relative.encode())
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CommandPolicyError("Review export refuses links and special files.")
            total += info.st_size
            if len(result) >= _MAX_FILES or total > _MAX_BYTES:
                raise CommandPolicyError("Review workspace exceeds export limits.")
            result[relative] = (hashlib.sha256(path.read_bytes()).hexdigest(), bool(info.st_mode & 0o111))
    return result


class DisposableWorkspace:
    """One independent checkout snapshot; no original Git metadata is mounted."""

    def __init__(self, source: Path):
        self.source = source
        self.correlation = correlation_id()
        self.closed = False
        self.patch: Path | None = None
        audit_event("workspace.requested", correlation=self.correlation)
        self._temp = tempfile.TemporaryDirectory(prefix="sterion-session-", dir="/tmp")
        self.directory = Path(self._temp.name)
        self.baseline = self.directory / "baseline"
        self.root = self.directory / "workspace"
        try:
            self.baseline.mkdir()
            self.commit = _snapshot(source, self.baseline)
            shutil.copytree(self.baseline, self.root)
            self.original = _manifest(self.baseline)
            audit_event("workspace.created", correlation=self.correlation, base_commit=self.commit)
        except BaseException:
            self._temp.cleanup()
            self.closed = True
            raise

    def validate(self):
        if self.closed or workspace_root() != self.source or not self.root.is_dir() or self.root.is_symlink():
            raise CommandPolicyError("Disposable workspace is closed or approved source changed.")

    def export_patch(self, *, expected_manifest: dict | None = None, quality_report: dict | None = None) -> Path | None:
        self.validate()
        audit_event("workspace.review_requested", correlation=self.correlation)
        try:
            updated = _manifest(self.root)
            if expected_manifest is not None and (
                updated != expected_manifest or _manifest(self.baseline) != self.original
            ):
                raise CommandPolicyError("Reviewed workspace changed before export.")
            changed = {p for p in self.original.keys() | updated.keys() if self.original.get(p) != updated.get(p)}
            for path in changed:
                _path_parts(path)  # Same protected paths as the controlled file interface.
                for tree in (self.baseline, self.root):
                    file = tree / path
                    if file.is_file():
                        data = file.read_bytes()
                        if b"\0" in data:
                            raise CommandPolicyError("Binary changes cannot be exported for text review.")
                        data.decode("utf-8")
                if path in updated and updated[path][1] and not self.original.get(path, ("", False))[1]:
                    raise CommandPolicyError("New executable files or executable mode changes cannot be exported.")
            if not changed:
                audit_event("workspace.review_ready", correlation=self.correlation, changed_files=0)
                return None
            patch = _git(
                self.directory,
                "diff",
                "--no-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--text",
                "--",
                "baseline",
                "workspace",
                codes=(1,),
            )
            if expected_manifest is not None and (
                _manifest(self.root) != expected_manifest or _manifest(self.baseline) != self.original
            ):
                raise CommandPolicyError("Reviewed workspace changed during export.")
            if not patch or len(patch) > _MAX_BYTES:
                raise CommandPolicyError("Review patch exceeds export limits.")
            # Private, uniquely named review directory outside both source and sandbox.
            review = Path(tempfile.mkdtemp(prefix="workspace-review-", dir=global_config_dir.resolve()))
            try:
                target = review / "changes.patch"
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(patch)
                (review / "base-commit.txt").write_text(self.commit + "\n", encoding="utf-8")
                (review / "base-commit.txt").chmod(0o600)
                if quality_report is not None:
                    fd = os.open(
                        review / "quality-review.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                    )
                    with os.fdopen(fd, "w", encoding="utf-8") as file:
                        json.dump(quality_report, file, indent=2, ensure_ascii=True)
                audit_event("workspace.review_ready", correlation=self.correlation, changed_files=len(changed))
            except BaseException:
                shutil.rmtree(review)
                raise
            self.patch = target
            return target
        except (OSError, UnicodeError, CommandPolicyError):
            audit_event("workspace.review_denied", correlation=self.correlation)
            raise CommandPolicyError(
                "Workspace changes could not be safely exported; original checkout unchanged."
            ) from None

    def close(self):
        if not self.closed:
            self._temp.cleanup()
            self.closed = True
            audit_event("workspace.closed", correlation=self.correlation)
