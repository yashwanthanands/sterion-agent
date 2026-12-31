"""Mandatory Linux resource supervision for external enterprise commands."""

import ctypes
import errno
import os
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from sterion_agent.environments.policy import CommandPolicyError, runtime_policy

_MIB = 1024 * 1024
_CGROUP_MOUNT = Path("/sys/fs/cgroup")
# Run only trusted code before entering bwrap; an untrusted payload never runs outside the cgroup.
_LAUNCHER = """
import os, resource, sys
with open(sys.argv[1] + '/cgroup.procs', 'w') as f:
    f.write('0')
resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[2]), int(sys.argv[2])))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
files = 512 if hard == resource.RLIM_INFINITY else min(512, hard)
resource.setrlimit(resource.RLIMIT_NOFILE, (files, files))
os.execve(sys.argv[3], sys.argv[3:], {})
"""
_DENIED_SYSCALLS = (
    "mount",
    "umount2",
    "pivot_root",
    "unshare",
    "setns",
    "ptrace",
    "bpf",
    "perf_event_open",
    "userfaultfd",
    "io_uring_setup",
    "keyctl",
    "add_key",
    "request_key",
    "kexec_load",
    "kexec_file_load",
    "reboot",
    "swapon",
    "swapoff",
    "open_by_handle_at",
    "init_module",
    "finit_module",
    "delete_module",
)


def _write(path: Path, value: str):
    # Never create ordinary files in place of kernel interfaces.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_NOFOLLOW), "w") as stream:
        stream.write(value)


def _configure_cgroup(path: Path, limits: dict[str, int]):
    values = {
        "cpu.max": f"{limits['cpu_millis'] * 100} 100000",
        "memory.max": str(limits["memory_mb"] * _MIB),
        "memory.swap.max": "0",
        "memory.oom.group": "1",
        "pids.max": str(limits["pids"]),
    }
    for name, value in values.items():
        _write(path / name, value)
        if (path / name).read_text().strip() != value:
            raise OSError("Resource limit did not take effect")
    if not (path / "cgroup.kill").is_file() or not (path / "cgroup.events").is_file():
        raise OSError("Required cgroup cleanup interfaces unavailable")


def _kill_cgroup(path: Path):
    _write(path / "cgroup.kill", "1")
    deadline = time.monotonic() + 5
    while "populated 0" not in (path / "cgroup.events").read_text().splitlines():
        if time.monotonic() >= deadline:
            raise RuntimeError("Sandbox cgroup cleanup could not be verified; stop the session.")
        time.sleep(0.05)


@contextmanager
def _cgroup(limits):
    child = None
    try:
        if not any(
            line.split(" - ", 1)[0].split()[4] == str(_CGROUP_MOUNT) and line.split(" - ", 1)[1].split()[0] == "cgroup2"
            for line in Path("/proc/self/mountinfo").read_text().splitlines()
        ):
            raise OSError("cgroup v2 is not mounted")
        root = Path(os.environ.get("STERION_CGROUP_ROOT", "")).resolve(strict=True)
        if root == _CGROUP_MOUNT or not root.is_relative_to(_CGROUP_MOUNT):
            raise OSError("Dedicated delegated cgroup required")
        if not {"cpu", "memory", "pids"} <= set((root / "cgroup.subtree_control").read_text().split()):
            raise OSError("Required controllers are not delegated")
        child = root / f"sterion-{uuid.uuid4().hex}"
        child.mkdir()
        _configure_cgroup(child, limits)
    except OSError:
        if child is not None and child.is_dir():
            child.rmdir()
        raise CommandPolicyError("Sandbox requires a delegated cgroup v2 with CPU, memory and PID limits.") from None
    try:
        yield child
    finally:
        try:
            _kill_cgroup(child)
            child.rmdir()
        except OSError:
            raise RuntimeError("Sandbox cgroup cleanup failed; stop the session.") from None


@contextmanager
def _seccomp():
    """Export a native-architecture deny filter; no filter is applied to the host."""
    try:
        lib = ctypes.CDLL("libseccomp.so.2")
        lib.seccomp_init.argtypes = [ctypes.c_uint32]
        lib.seccomp_init.restype = ctypes.c_void_p
        lib.seccomp_release.argtypes = [ctypes.c_void_p]
        lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
        lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
        lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
        lib.seccomp_rule_add.restype = ctypes.c_int
        lib.seccomp_export_bpf.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.seccomp_export_bpf.restype = ctypes.c_int
        ctx = lib.seccomp_init(0x7FFF0000)  # allow except explicit deny rules
        if not ctx:
            raise OSError("seccomp initialization failed")
        try:
            for name, error in [(name, errno.EPERM) for name in _DENIED_SYSCALLS] + [("clone3", errno.ENOSYS)]:
                nr = lib.seccomp_syscall_resolve_name(name.encode())
                if nr >= 0 and lib.seccomp_rule_add(ctx, 0x00050000 | error, nr, 0) != 0:
                    raise OSError("seccomp rule failed")
            with tempfile.TemporaryFile() as fd:
                if lib.seccomp_export_bpf(ctx, fd.fileno()) != 0:
                    raise OSError("seccomp export failed")
                fd.seek(0)
                # Transfer ownership so exceptions from the caller are not misclassified.
                exported = os.dup(fd.fileno())
        finally:
            lib.seccomp_release(ctx)
    except (OSError, AttributeError):
        raise CommandPolicyError("Mandatory sandbox seccomp filter unavailable.") from None
    with os.fdopen(exported, "rb") as fd:
        yield fd


def _check_disk(roots, max_bytes, max_entries):
    """Bound observed writable trees; this is sampling, not a filesystem quota."""
    total = entries = 0

    def on_error(error):
        if not isinstance(error, FileNotFoundError):
            raise error

    for root in roots:
        # fwalk uses directory descriptors and checks directory identity before descending.
        for _, directories, files, fd in os.fwalk(root, follow_symlinks=False, onerror=on_error):
            for name in directories + files:
                entries += 1
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    total += max(info.st_size, info.st_blocks * 512)
                if total > max_bytes or entries > max_entries:
                    raise CommandPolicyError("Sandbox writable tree resource limit exceeded.")


def _capture(process, *, timeout, max_output, check, kill):
    deadline = time.monotonic() + timeout
    output = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            next_check = 0.0
            while selector.get_map() or process.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    raise subprocess.TimeoutExpired("sandbox", timeout)
                if now >= next_check:
                    check()
                    next_check = now + 0.5
                delay = min(0.1, max(0, deadline - time.monotonic()))
                if not selector.get_map():
                    time.sleep(delay)
                    continue
                for key, _ in selector.select(delay):
                    chunk = os.read(key.fd, min(65536, max_output + 1 - len(output)))
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        output.extend(chunk)
                        if len(output) > max_output:
                            raise CommandPolicyError("Sandbox command output limit exceeded.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("sandbox", timeout)
            code = process.wait(timeout=remaining)
            kill()  # descendants must be gone before final disk check or returning output
            check()
            return subprocess.CompletedProcess([], code, output.decode("utf-8", "replace"))
    finally:
        try:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            kill()
            process.wait(timeout=5)
        finally:
            process.stdout.close()


def run_sandbox(argv, *, timeout, writable_roots, build=False, **kwargs):
    """Run a health probe then the authorized payload, with no unsandboxed fallback."""
    del kwargs  # The trusted launch below fixes all subprocess options.
    limits = runtime_policy()
    max_time = limits["build_timeout_seconds" if build else "command_timeout_seconds"]
    deadline = time.monotonic() + min(timeout, max_time)
    mb = limits["build_mb" if build else "workspace_mb"]
    entries = limits["build_entries" if build else "workspace_entries"]

    def check():
        _check_disk(writable_roots, mb * _MIB, entries)

    check()
    with _seccomp() as fd:
        separator = argv.index("--")
        prefix = argv[:separator]
        tmpfs = prefix.index("--tmpfs")
        prefix[tmpfs:tmpfs] = ["--size", str(limits["tmp_mb"] * _MIB)]
        prefix.extend(["--seccomp", str(fd.fileno())])

        def invoke(payload, seconds):
            if seconds <= 0:
                raise subprocess.TimeoutExpired("sandbox", timeout)
            with _cgroup(limits) as group:
                fd.seek(0)
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        "-S",
                        "-c",
                        _LAUNCHER,
                        str(group),
                        str(limits["file_mb"] * _MIB),
                        *prefix,
                        "--",
                        *payload,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env={},
                    cwd="/",
                    start_new_session=True,
                    pass_fds=(fd.fileno(),),
                )
                return _capture(
                    process,
                    timeout=seconds,
                    max_output=limits["output_kb"] * 1024,
                    check=check,
                    kill=lambda: _kill_cgroup(group),
                )

        probe = invoke(["/usr/bin/true"], min(10, deadline - time.monotonic()))
        if probe.returncode != 0:
            raise CommandPolicyError("Sandbox runtime health check failed; no host fallback.")
        return invoke(argv[separator + 1 :], deadline - time.monotonic())
