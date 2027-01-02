"""Metadata-only, append-only enterprise audit events."""

import json
import os
import stat
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from uuid import uuid4

from sterion_agent import global_config_dir
from sterion_agent.utils.security import redact, redact_model_payload

_SESSION = ContextVar("sterion_audit_session", default=None)
_PROCESS_SESSION = uuid4().hex


class AuditError(RuntimeError):
    """An enterprise audit event could not be recorded."""


def enterprise_audit_enabled() -> bool:
    return os.getenv("STERION_ENTERPRISE_MODE", "").strip().lower() in {"1", "true", "yes", "on"}


def correlation_id() -> str:
    return uuid4().hex


def _audit_path() -> Path:
    path = Path(os.getenv("STERION_AUDIT_FILE") or global_config_dir / "audit.jsonl")
    if not path.is_absolute() or path.is_symlink():
        raise AuditError("Enterprise audit file must be an absolute, non-symlink path.")
    path = path.parent.resolve() / path.name
    if workspace := os.getenv("STERION_WORKSPACE_ROOT"):
        if path.is_relative_to(Path(workspace).resolve()):
            raise AuditError("Enterprise audit file must be outside the workspace.")
    protected = [global_config_dir / ".env"]
    protected += [
        Path(value)
        for key in ("STERION_MODEL_POLICY_FILE", "STERION_COMMAND_POLICY_FILE", "LITELLM_MODEL_REGISTRY_PATH")
        if (value := os.getenv(key))
    ]
    if any(path == p.resolve() for p in protected):
        raise AuditError("Enterprise audit file must be separate from configuration and policy files.")
    return path


def audit_event(event: str, *, correlation: str | None = None, **metadata) -> None:
    if not enterprise_audit_enabled():
        return
    record = redact(
        {
            "schema_version": 1,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": _SESSION.get() or _PROCESS_SESSION,
            "correlation_id": correlation or correlation_id(),
            "event": event,
            **metadata,
        }
    )
    # Caller metadata is intentionally limited to known identifiers, decisions and numeric usage.
    line = (json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode()
    try:
        fd = os.open(
            _audit_path(),
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            0o600,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or (os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid()))
            ):
                raise AuditError("Enterprise audit file must be private, regular and owned by the executing user.")
            if os.write(fd, line) != len(line):
                raise AuditError("Enterprise audit write was incomplete.")
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        raise AuditError("Enterprise audit file could not be written.") from None


def audit_denials(error_type: type[Exception], category: str):
    def decorate(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except error_type:
                audit_event("policy.denied", category=category)
                raise

        return wrapper

    return decorate


def audit_session(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not enterprise_audit_enabled():
            return func(*args, **kwargs)
        token = _SESSION.set(correlation_id())
        try:
            audit_event("session.started")
            try:
                result = func(*args, **kwargs)
            except BaseException:
                audit_event("session.finished", outcome="error")
                raise
            audit_event("session.finished", outcome="completed")
            return result
        finally:
            _SESSION.reset(token)

    return wrapper


def usage_metadata(response) -> dict[str, int]:
    usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    result = {}
    for name in ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens", "total_tokens"):
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if type(value) is int and value >= 0:
            result[name] = value
    return result


def audited_model_call(transport, *, model: str, **kwargs):
    from sterion_agent.models.policy import ModelPolicyError, gateway_required

    if gateway_required():
        raise ModelPolicyError("Direct provider calls are disabled in gateway mode.")
    kwargs = redact_model_payload(kwargs)
    if not enterprise_audit_enabled():
        return transport(model=model, **kwargs)
    from sterion_agent.models.budget import governed_model_call

    correlation = correlation_id()
    metadata = {"model": model[:256], "provider": model.partition("/")[0]}
    audit_event("model.requested", correlation=correlation, **metadata)
    try:
        response = governed_model_call(transport, model=model, correlation=correlation, **kwargs)
    except BaseException:
        audit_event("model.finished", correlation=correlation, outcome="error", **metadata)
        raise
    audit_event("model.finished", correlation=correlation, outcome="success", **metadata, **usage_metadata(response))
    return response
