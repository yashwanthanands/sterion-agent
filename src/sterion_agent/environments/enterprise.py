"""Isolated, fail-closed Linux execution for enterprise mode."""

import platform
import subprocess
from pathlib import Path
from subprocess import run as run_sandbox
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from sterion_agent.environments.files import FILE_PREFIX, execute_file_action
from sterion_agent.environments.local import LocalEnvironment
from sterion_agent.environments.policy import (
    CommandPolicyError,
    command_decision,
    load_command_policy,
    parse_command,
    request_approval,
    validate_workspace_mount,
    workspace_cwd,
    workspace_root,
)
from sterion_agent.environments.workspace import DisposableWorkspace
from sterion_agent.utils.audit import audit_event, correlation_id
from sterion_agent.utils.security import redact

_BWRAP = Path("/usr/bin/bwrap")


class EnterpriseEnvironmentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cwd: str = ""
    timeout: int = Field(default=30, gt=0)
    env: dict[str, str] = {}  # Compatibility with existing presets; never forwarded.


class EnterpriseEnvironment:
    def __init__(self, **kwargs):
        self.config = EnterpriseEnvironmentConfig(**kwargs)
        source = workspace_root()
        load_command_policy()
        if platform.system() != "Linux" or not _BWRAP.is_file():
            raise CommandPolicyError("Enterprise execution requires Linux and /usr/bin/bwrap; no host fallback.")
        self.workspace = DisposableWorkspace(source)
        self.root = self.workspace.root
        try:
            workspace_cwd(self.root, self.config.cwd)
        except BaseException:
            self.workspace.close()
            raise

    def close(self):
        self.workspace.close()

    def __enter__(self):
        self.workspace.validate()
        return self

    def __exit__(self, *args):
        self.close()

    def _sandbox_argv(self, argv: tuple[str, ...], cwd: str) -> list[str]:
        cmd = [
            str(_BWRAP),
            "--unshare-all",
            "--unshare-user",
            "--unshare-net",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--clearenv",
        ]
        for directory in ("/usr", "/bin", "/lib", "/lib64", "/etc/alternatives"):
            if Path(directory).is_dir():
                cmd.extend(["--ro-bind", directory, directory])
        return [
            *cmd,
            "--tmpfs",
            "/tmp",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--bind",
            str(self.root),
            "/workspace",
            "--chdir",
            cwd,
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--setenv",
            "HOME",
            "/tmp",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--",
            f"/usr/bin/{argv[0]}",
            *argv[1:],
        ]

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict[str, Any]:
        command = action.get("command", "") if isinstance(action, dict) else ""
        if isinstance(command, str) and command.startswith(FILE_PREFIX):
            return execute_file_action(self.root, command, validate=self.workspace.validate)
        correlation = correlation_id()
        audit_event("command.requested", correlation=correlation)
        try:
            self.workspace.validate()
            target = workspace_cwd(self.root, cwd or self.config.cwd)
            argv = parse_command(command)
            if command_decision(argv) == "approve":
                audit_event("command.approval_requested", correlation=correlation, executable=argv[0])
                approved = request_approval(argv, target)
                audit_event(
                    "command.approval_decided", correlation=correlation, outcome="approved" if approved else "rejected"
                )
                if not approved:
                    raise CommandPolicyError("Command requires explicit interactive approval; not executed.")
                # Revalidate after a potentially long wait for the human decision.
                self.workspace.validate()
                if workspace_cwd(self.root, cwd or self.config.cwd) != target:
                    raise CommandPolicyError("Approved workspace changed; command not executed.")
                command_decision(argv)
            validate_workspace_mount(self.root)
            audit_event("command.authorized", correlation=correlation, executable=argv[0])
            result = run_sandbox(
                self._sandbox_argv(argv, target),
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={},
                cwd="/",
                timeout=timeout or self.config.timeout,
            )
            output = {"output": result.stdout, "returncode": result.returncode, "exception_info": ""}
        except CommandPolicyError as exc:
            audit_event("command.denied", correlation=correlation)
            return {"output": "", "returncode": 126, "exception_info": str(exc)}
        except (OSError, subprocess.TimeoutExpired):
            audit_event("command.finished", correlation=correlation, outcome="error")
            return {
                "output": "",
                "returncode": 126,
                "exception_info": "Isolated command failed or timed out; no host fallback.",
            }
        audit_event("command.finished", correlation=correlation, outcome="completed", returncode=result.returncode)
        output = redact(output)
        LocalEnvironment._check_finished(self, output)
        return output

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        return {**platform.uname()._asdict(), "cwd": "/workspace", **kwargs}

    def serialize(self) -> dict:
        return {
            "info": {
                "config": {
                    "environment": {"cwd": "/workspace", "timeout": self.config.timeout},
                    "environment_type": f"{type(self).__module__}.{type(self).__name__}",
                }
            }
        }
