"""Basic credential hygiene for Sterion-controlled output and child environments."""

import base64
import json
import logging
import os
import re
from collections.abc import Mapping
from threading import Lock
from urllib.parse import quote

REDACTED = "[REDACTED]"
_SENSITIVE_NAME = re.compile(
    r"(?:^|_)(?:api_?key|access_key(?:_id)?|private_key|password|passwd|pwd|passphrase|secrets?|client_secret|"
    r"token|authorization|credentials?|connection_string|sas|auth_token|session_key|storage_key|account_key|"
    r"client_assertion|shared_access_signature|(?:db|database|jdbc|mysql|postgres|redis|mssql)_pass)$",
    re.IGNORECASE,
)
_ASSIGNMENT_KEY = re.compile(r"""(?i)(?P<key>[\w.-]+)["']?[ \t]*(?P<delimiter>[:=])[ \t]*""")
_QUOTED_VALUE = re.compile(
    r"""(?:"(?:\\.|[^"\\])*"|'(?:''|\\.|[^'\\])*'|\{(?:\}\}|[^}])*\}|\$\{[^}\r\n]*\}|\[REDACTED\])"""
)
_PLAIN_VALUE = re.compile(r"""[^\s,;\]\}\"'&]+""")
_BASIC = re.compile(r"""(?i)(\bAuthorization["']?[ \t]*[:=][ \t]*["']?Basic[ \t]+)[A-Za-z0-9+/=]+""")
_BEARER = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+")
_TOKEN_PATTERN = re.compile(r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|AKIA[A-Z0-9]{16})\b")
_PEM = re.compile(r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?)-----.*?(?:-----END \1-----|\Z)", re.DOTALL)
_URL_CREDENTIALS = re.compile(r"(?i)(\b(?:[a-z][a-z0-9+.-]*:)*[a-z][a-z0-9+.-]*://)[^/\s@:#]+:[^/\s@]+@")
_ORACLE_CREDENTIALS = re.compile(r"(?i)(jdbc:oracle:thin:)[^/\s@]+/[^\s@]+@")
_XML_SECRET = re.compile(
    r"(?is)<(?P<tag>(?:[\w.-]+:)?[\w.-]*(?:password|passwd|pwd|passphrase|private[-_]?key|secret|token|api[-_]?key))"
    r"(?:\s[^<>]*?)?>(?P<value>.*?)</(?P=tag)\s*>"
)
_LINE_ASSIGNMENT = re.compile(r"(?P<indent>[ \t]*)(?:-[ \t]+)?(?P<key>[\w.-]+)[ \t]*[:=][ \t]*")
_REFERENCE = re.compile(r"(?:\$[A-Za-z_][\w]*|\$\{[A-Za-z_][\w.:-]*\})\Z")
_CODE_EXPRESSION = re.compile(
    r"(?:os\.(?:getenv|environ(?:\.get)?)|System\.(?:getenv|getProperty)|(?:env|config)\.get|tokens)[\[(]"
)
_registered: set[str] = set()
_lock = Lock()


def is_sensitive_name(name: str) -> bool:
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).replace("-", "_").replace(".", "_")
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
    return values | _secret_values({k: v for k, v in os.environ.items() if k != "PWD"}) | _secret_values(data)


def _encoded_secrets(secrets: set[str]) -> set[str]:
    result = set(secrets)
    for secret in secrets:
        if len(secret) >= 4 and secret != REDACTED:
            raw = secret.encode("utf-8", errors="surrogatepass")
            result.update(
                {
                    quote(secret, safe="", errors="surrogatepass"),
                    base64.b64encode(raw).decode(),
                    base64.urlsafe_b64encode(raw).decode(),
                }
            )
            result.update(
                encoded.rstrip("=")
                for encoded in (base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode())
            )
    return result


def _redact_multiline(value: str) -> str:
    """Mask YAML block scalars and Java properties continuation values."""
    lines = value.splitlines(keepends=True)
    output = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _LINE_ASSIGNMENT.match(line)
        i += 1
        if not m or not is_sensitive_name(m["key"]):
            output.append(line)
            continue
        tail = line[m.end() :].rstrip("\r\n")
        block = re.fullmatch(r"[|>](?:[1-9][+-]?|[+-][1-9]?)?(?:[ \t]+#.*)?", tail)
        continued = len(tail) - len(tail.rstrip("\\"))
        if not block and continued % 2 == 0:
            output.append(line)
            continue
        output.append(line[: m.end()] + REDACTED + ("\n" if line.endswith("\n") else ""))
        if block:
            indent = m.start("key")
            while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip(" \t")) > indent):
                i += 1
        else:
            while i < len(lines) and continued % 2:
                following = lines[i].rstrip("\r\n")
                continued = len(following) - len(following.rstrip("\\"))
                i += 1
    return "".join(output)


def _redact_text(value: str, secrets: set[str]) -> str:
    # Match long secrets first, without rewriting an existing redaction marker.
    for secret in sorted(secrets, key=len, reverse=True):
        if secret and (value == secret or len(secret) >= 4):
            value = REDACTED.join(part.replace(secret, REDACTED) for part in value.split(REDACTED))
    value = _PEM.sub(REDACTED, value)
    value = _URL_CREDENTIALS.sub(r"\1" + REDACTED + "@", value)
    value = _ORACLE_CREDENTIALS.sub(r"\1" + REDACTED + "@", value)
    value = _XML_SECRET.sub(
        lambda m: m[0][: m.start("value") - m.start()] + REDACTED + m[0][m.end("value") - m.start() :], value
    )
    value = _BASIC.sub(r"\1" + REDACTED, value)
    value = _BEARER.sub(r"\1" + REDACTED, value)
    value = _TOKEN_PATTERN.sub(REDACTED, value)
    value = _redact_multiline(value)

    parts = []
    pos = 0
    for match in _ASSIGNMENT_KEY.finditer(value):
        if match.start() < pos or not is_sensitive_name(match["key"]):
            continue
        start = match.end()
        # Preserve ordinary source expressions and references, not literal default values.
        if match["delimiter"] == "=" and " " in match[0] and _CODE_EXPRESSION.match(value, start):
            continue
        payload = _QUOTED_VALUE.match(value, start)
        if payload:
            raw = payload[0]
            if raw == REDACTED or (_REFERENCE.fullmatch(raw) and ":" not in raw):
                continue
            wrapper = raw[0] if raw[0] in "\"'" else ""
            end = payload.end()
        else:
            line_start = value.rfind("\n", 0, match.start()) + 1
            prefix = value[line_start : match.start()]
            # Full scalar for a line-oriented config value or a connection-string field.
            if not prefix.strip(" \t-"):
                raw = re.match(r"[^\r\n]*", value[start:])[0].split(" #", 1)[0].rstrip()
                # A connection string can start with Password=; preserve subsequent fields.
                raw = re.split(r";(?=[ \t]*[\w.-]+[ \t]*=)", raw, maxsplit=1)[0]
                end = start + len(raw)
            elif prefix.rstrip().endswith(";"):
                raw = re.match(r"[^\r\n;\"']*", value[start:])[0].rstrip()
                end = start + len(raw)
            elif match["delimiter"] == ":" and prefix.rstrip().endswith(("{", ",")):
                raw = re.match(r"""[^\r\n,}\]"']*""", value[start:])[0].rstrip()
                end = start + len(raw)
            else:
                scalar = _PLAIN_VALUE.match(value, start)
                if not scalar:
                    continue
                raw, end = scalar[0], scalar.end()
            if not raw or _REFERENCE.fullmatch(raw) or raw == REDACTED:
                continue
            wrapper = ""
        parts.append(value[pos:start] + wrapper + REDACTED + wrapper)
        pos = end
    return "".join(parts) + value[pos:]


def redact(data, *, additional_secrets=None):
    """Return a redacted copy without altering the model's authentication configuration."""
    secrets = _encoded_secrets(_known_secrets(data) | _secret_values(additional_secrets))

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
            # Tool arguments often contain serialized JSON. Preserve its syntax if redaction is needed.
            if value.lstrip().startswith(("{", "[")):
                try:
                    parsed = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    if isinstance(parsed, (dict, list)):
                        sanitized = visit(parsed)
                        return value if sanitized == parsed else json.dumps(sanitized, ensure_ascii=False)
            return _redact_text(value, secrets)
        return value

    return visit(data)


def redact_model_payload(payload: dict) -> dict:
    """Sanitize content fields without rewriting provider authentication or routing options."""
    content_fields = {"messages", "input", "prompt", "instructions", "system"}
    result = {
        key: redact(value, additional_secrets=payload) if key in content_fields else value
        for key, value in payload.items()
    }
    if isinstance(result.get("extra_body"), dict):
        result["extra_body"] = {
            key: redact(value, additional_secrets=payload) if key in content_fields else value
            for key, value in result["extra_body"].items()
        }
    return result


def safe_command_env(env: Mapping[str, str]) -> dict[str, str]:
    """Remove credential variables and aliases containing a known credential."""
    secrets = _encoded_secrets(_known_secrets({k: v for k, v in env.items() if k != "PWD"}))
    return {
        key: value
        for key, value in env.items()
        if (key == "PWD" or not is_sensitive_name(key))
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
