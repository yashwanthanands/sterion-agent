"""Basic credential hygiene for Sterion-controlled output and child environments."""

import logging
import os
import re
from collections.abc import Mapping
from threading import Lock

REDACTED = "[REDACTED]"
_SENSITIVE_NAME = re.compile(
    r"(?:^|_)(?:api_?key|access_key(?:_id)?|private_key|password|passwd|secrets?|client_secret|"
    r"token|authorization|credentials?|connection_string|sas|auth_token|session_key|storage_key)$",
    re.IGNORECASE,
)
_ASSIGNMENT_KEY = re.compile(r"""(?i)(?P<key>[\w.-]+)["']?\s*[:=]\s*""")
_ASSIGNMENT_VALUE = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\[REDACTED\]|[^\s,;\]\}"']+)""")
_BEARER = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+")
_TOKEN_PATTERN = re.compile(r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|AKIA[A-Z0-9]{16})\b")
_registered: set[str] = set()
_lock = Lock()


def is_sensitive_name(name: str) -> bool:
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).replace("-", "_")
    return bool(_SENSITIVE_NAME.search(name)) or name.upper() in {"DOCKER_AUTH_CONFIG", "AZURE_CLIENT_CERTIFICATE_PATH"}


def _secret_values(data) -> set[str]:
    values = set()
    if isinstance(data, Mapping):
        for key, value in data.items():
            if is_sensitive_name(str(key)) and isinstance(value, str) and value:
                values.add(value)
            else:
                values.update(_secret_values(value))
    elif isinstance(data, (tuple, list)):
        for value in data:
            values.update(_secret_values(value))
    return values


def register_secrets(data) -> None:
    """Remember configured credential values for subsequent output redaction."""
    with _lock:
        _registered.update(_secret_values(data))


def _known_secrets(data=None) -> set[str]:
    with _lock:
        values = _registered.copy()
    return values | _secret_values(os.environ) | _secret_values(data)


def _redact_text(value: str, secrets: set[str]) -> str:
    # Match long secrets first and avoid replacing every occurrence of a one-character value.
    for secret in sorted(secrets, key=len, reverse=True):
        if value == secret or len(secret) >= 4:
            value = value.replace(secret, REDACTED)
    value = _BEARER.sub(r"\1" + REDACTED, value)
    value = _TOKEN_PATTERN.sub(REDACTED, value)

    parts = []
    pos = 0
    for match in _ASSIGNMENT_KEY.finditer(value):
        if match.start() < pos or not is_sensitive_name(match["key"].rsplit(".", 1)[-1]):
            continue
        payload = _ASSIGNMENT_VALUE.match(value, match.end())
        if payload is None:
            continue
        raw = payload[0]
        quote = raw[0] if raw[0] in "\"'" and raw[-1] == raw[0] else ""
        if not quote and raw != REDACTED:
            if (
                not match[0].endswith("=")
                or any(char.isspace() for char in match[0])
                or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", raw)
            ):
                continue
        parts.append(value[pos : payload.start()] + quote + REDACTED + quote)
        pos = payload.end()
    return "".join(parts) + value[pos:]


def redact(data):
    """Return a redacted copy without altering the model's authentication configuration."""
    secrets = _known_secrets(data)

    def visit(value):
        if isinstance(value, Mapping):
            return {
                (_redact_text(key, secrets) if isinstance(key, str) else key): REDACTED
                if is_sensitive_name(str(key)) and item is not None
                else visit(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [visit(item) for item in value]
        if isinstance(value, tuple):
            return tuple(visit(item) for item in value)
        if isinstance(value, str):
            return _redact_text(value, secrets)
        return value

    return visit(data)


def safe_command_env(env: Mapping[str, str]) -> dict[str, str]:
    """Remove credential variables and aliases containing a known credential."""
    secrets = _known_secrets(env)
    return {
        key: value
        for key, value in env.items()
        if not is_sensitive_name(key)
        and not any(value == secret or (len(secret) >= 4 and secret in value) for secret in secrets)
    }


class CredentialFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True
