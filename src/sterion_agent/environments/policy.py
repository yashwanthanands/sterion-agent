"""Enterprise command policy, independent of agent-supplied configuration."""

import json
import os
import re
import shlex
import stat
import sys
from pathlib import Path

from sterion_agent import global_config_dir
from sterion_agent.models.policy import enterprise_mode_enabled
from sterion_agent.utils.audit import audit_denials
from sterion_agent.utils.security import redact

FILE_OPERATIONS = frozenset({"read", "create", "replace", "mkdir"})
ENTERPRISE_CLASS = "sterion_agent.environments.enterprise.EnterpriseEnvironment"
_EXECUTABLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*\Z")
_BLOCKED = frozenset(
    {
        "sterion-file",
        "sh",
        "bash",
        "dash",
        "zsh",
        "ksh",
        "fish",
        "sudo",
        "su",
        "doas",
        "pkexec",
        "rm",
        "dd",
        "mkfs",
        "mount",
        "umount",
        "nsenter",
        "unshare",
        "bwrap",
        "chroot",
        "reboot",
        "shutdown",
        "poweroff",
        "halt",
        "systemctl",
        "docker",
        "podman",
        "singularity",
        "apptainer",
        "curl",
        "wget",
        "ssh",
        "scp",
        "sftp",
        "nc",
        "netcat",
        "socat",
        "env",
        "xargs",
        "nohup",
        "setsid",
    }
)


class CommandPolicyError(ValueError):
    """An enterprise execution requirement was not satisfied."""


@audit_denials(CommandPolicyError, "environment")
def deny_unmanaged_environment() -> None:
    if enterprise_mode_enabled():
        raise CommandPolicyError("Enterprise mode requires the isolated enterprise environment.")


def enforce_environment_instance(env) -> None:
    if enterprise_mode_enabled():
        from sterion_agent.environments.enterprise import EnterpriseEnvironment

        if type(env) is not EnterpriseEnvironment:
            deny_unmanaged_environment()


def parse_command(command: str) -> tuple[str, ...]:
    if not isinstance(command, str) or not command or any(ord(c) < 32 or ord(c) == 127 for c in command):
        raise CommandPolicyError("Command must be a single line of literal arguments.")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        argv = tuple(lexer)
    except ValueError:
        raise CommandPolicyError("Invalid command quoting.") from None
    if not argv or not _EXECUTABLE.fullmatch(argv[0]):
        raise CommandPolicyError("Command must start with a bare executable name.")
    if any(arg and all(c in "();<>|&" for c in arg) for arg in argv):
        raise CommandPolicyError("Shell operators are not supported in enterprise mode.")
    if argv[0] in _BLOCKED or argv[0].startswith("mkfs."):
        raise CommandPolicyError("Command is blocked in enterprise mode.")
    return argv


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CommandPolicyError("Duplicate command policy key.")
        result[key] = value
    return result


def _policy_path() -> Path:
    value = os.getenv("STERION_COMMAND_POLICY_FILE")
    if not value or not Path(value).is_absolute():
        raise CommandPolicyError("Enterprise mode requires an absolute STERION_COMMAND_POLICY_FILE.")
    return Path(value).resolve()


def workspace_root() -> Path:
    value = os.getenv("STERION_WORKSPACE_ROOT")
    if not value or not Path(value).is_absolute():
        raise CommandPolicyError("Enterprise mode requires an absolute STERION_WORKSPACE_ROOT.")
    root = Path(value).resolve()
    home = Path.home().resolve()
    private_dirs = [
        global_config_dir.resolve(),
        *(
            home / name
            for name in (".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".config", ".local/share/keyrings")
        ),
    ]
    protected = [home, _policy_path(), *(p.resolve() for p in private_dirs)]
    for key in ("STERION_MODEL_POLICY_FILE", "LITELLM_MODEL_REGISTRY_PATH"):
        if path := os.getenv(key):
            protected.append(Path(path).resolve())
    system_paths = [
        Path(p).resolve()
        for p in ("/etc", "/usr", "/proc", "/sys", "/dev", "/run", "/boot", "/var/lib", "/bin", "/lib", "/lib64")
    ]
    if (
        not root.is_dir()
        or root in {Path(p).resolve() for p in ("/", "/tmp", "/var/tmp", "/home", "/var", "/mnt", "/workspace")}
        or any(p.is_relative_to(root) for p in protected)
        or any(root.is_relative_to(p.resolve()) for p in private_dirs)
        or any(root.is_relative_to(p) or p.is_relative_to(root) for p in system_paths)
    ):
        raise CommandPolicyError(
            "Workspace must be a dedicated directory outside protected locations and policy files."
        )
    return root


def validate_workspace_mount(root: Path) -> None:
    """Reject nested mounts and special or multiply linked files in the writable tree."""
    try:
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
            if mount != root and mount.is_relative_to(root):
                raise CommandPolicyError("Nested mounts are not permitted inside the enterprise workspace.")

        def raise_walk_error(exc):
            raise exc

        for directory, dirs, files in os.walk(root, followlinks=False, onerror=raise_walk_error):
            for name in dirs + files:
                info = (Path(directory) / name).lstat()
                if stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise CommandPolicyError("Workspace contains a special file or hard link; use a dedicated copy.")
    except OSError:
        raise CommandPolicyError("Could not verify the enterprise workspace contents.") from None


def workspace_cwd(root: Path, cwd: str) -> str:
    path = (root / cwd).resolve()
    if not path.is_relative_to(root) or not path.is_dir():
        raise CommandPolicyError("Working directory is outside the approved workspace or does not exist.")
    return str(Path("/workspace") / path.relative_to(root))


# Overrides can only tighten these per-command ceilings.
RUNTIME_DEFAULTS = {
    "memory_mb": 2048,
    "cpu_millis": 2000,
    "pids": 128,
    "file_mb": 128,
    "tmp_mb": 256,
    "output_kb": 256,
    "command_timeout_seconds": 120,
    "build_timeout_seconds": 900,
    "workspace_mb": 128,
    "build_mb": 3072,
    "workspace_entries": 20000,
    "build_entries": 150000,
}


def runtime_policy() -> dict[str, int]:
    return _load_policy()[4]


def _load_policy() -> tuple[set[tuple[str, ...]], set[str], set[str], dict | None, dict[str, int]]:
    try:
        data = json.loads(_policy_path().read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise CommandPolicyError("Enterprise command policy could not be loaded.") from None
    if (
        not isinstance(data, dict)
        or not {"allow", "approve"} <= set(data) <= {"allow", "approve", "file_operations", "java_build", "runtime"}
        or any(not isinstance(data[k], list) for k in data if k not in {"java_build", "runtime"})
    ):
        raise CommandPolicyError("Invalid enterprise command policy structure.")
    allowed = {parse_command(command) for command in data["allow"]}
    approval = set()
    for executable in data["approve"]:
        if not isinstance(executable, str) or parse_command(executable) != (executable,):
            raise CommandPolicyError("Invalid command approval executable.")
        approval.add(executable)
    operations = data.get("file_operations", [])
    if any(not isinstance(op, str) or op not in FILE_OPERATIONS for op in operations):
        raise CommandPolicyError("Invalid enterprise file operation.")
    build = data.get("java_build")
    if "java_build" in data and (
        not isinstance(build, dict)
        or not {"java_home"} <= set(build) <= {"java_home", "maven_repository", "gradle_modules", "timeout_seconds"}
        or not {"maven_repository", "gradle_modules"} & set(build)
        or any(not isinstance(v, str) or not Path(v).is_absolute() for k, v in build.items() if k != "timeout_seconds")
        or type(build.get("timeout_seconds", 180)) is not int
        or not 1 <= build.get("timeout_seconds", 180) <= 900
    ):
        raise CommandPolicyError("Invalid enterprise Java build policy.")
    runtime = data.get("runtime", {})
    if (
        not isinstance(runtime, dict)
        or not set(runtime) <= set(RUNTIME_DEFAULTS)
        or any(type(v) is not int or not 1 <= v <= RUNTIME_DEFAULTS[k] for k, v in runtime.items())
        or runtime.get("cpu_millis", 2000) < 10
    ):
        raise CommandPolicyError("Invalid enterprise runtime limits.")
    return allowed, approval, set(operations), build, RUNTIME_DEFAULTS | runtime


def load_command_policy() -> tuple[set[tuple[str, ...]], set[str]]:
    allowed, approval, _, _, _ = _load_policy()
    return allowed, approval


def java_build_policy() -> dict:
    if (build := _load_policy()[3]) is None:
        raise CommandPolicyError("Enterprise Java builds require an explicit java_build policy.")
    return build


def file_operation_allowed(operation: str) -> None:
    if operation not in _load_policy()[2]:
        raise CommandPolicyError("File operation is not approved by the enterprise policy.")


def command_decision(argv: tuple[str, ...]) -> str:
    allowed, approval = load_command_policy()
    if argv in allowed:
        return "allow"
    if argv[0] in approval:
        return "approve"
    raise CommandPolicyError("Command is not approved by the enterprise policy.")


def request_approval(argv: tuple[str, ...], cwd: str) -> bool:
    if sys.stdin is None or sys.stderr is None or not sys.stdin.isatty() or not sys.stderr.isatty():
        return False
    # repr prevents terminal control sequences in model-supplied arguments from altering the prompt.
    print(
        redact(f"Enterprise approval required in {cwd!r}: {shlex.join(argv)!r}\nType APPROVE to execute once: "),
        file=sys.stderr,
        end="",
        flush=True,
    )
    try:
        return input() == "APPROVE"
    except (EOFError, KeyboardInterrupt):
        return False
