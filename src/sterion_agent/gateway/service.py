"""Restricted text-chat gateway and durable EUR reservation ledger."""

import hashlib
import hmac
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sterion_agent.models.policy import _endpoint
from sterion_agent.utils.security import redact

MAX_BODY = 512 * 1024
MICROS_PER_EUR = 1_000_000


class GatewayDenied(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _integer(value, maximum=1_000_000_000):
    if type(value) is not int or not 0 < value <= maximum:
        raise ValueError("Invalid positive gateway limit.")
    return value


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value):
        raise ValueError("Invalid gateway identifier.")
    return value


def load_policy(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or set(data) != {"monthly_budget_micros_eur", "models", "developers"}:
        raise ValueError("Invalid gateway policy.")
    _integer(data["monthly_budget_micros_eur"], 100 * MICROS_PER_EUR)
    if (
        not isinstance(data["models"], dict)
        or not data["models"]
        or not isinstance(data["developers"], dict)
        or not data["developers"]
    ):
        raise ValueError("Gateway requires models and developers.")
    for alias, model in data["models"].items():
        _identifier(alias)
        if not isinstance(model, dict) or set(model) != {
            "endpoint",
            "deployment",
            "api_version",
            "credential_env",
            "max_input_bytes",
            "input_token_reserve",
            "max_output_tokens",
            "input_micros_per_token",
            "output_micros_per_token",
        }:
            raise ValueError("Invalid gateway model policy.")
        _endpoint(model["endpoint"], "azure")
        for field in ("deployment", "api_version", "credential_env"):
            _identifier(model[field])
        for field in (
            "max_input_bytes",
            "input_token_reserve",
            "max_output_tokens",
            "input_micros_per_token",
            "output_micros_per_token",
        ):
            _integer(model[field], MAX_BODY if field == "max_input_bytes" else 1_000_000)
        if model["input_token_reserve"] < model["max_input_bytes"] + 2048:
            raise ValueError("Input reservation must cover the byte bound plus chat overhead.")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*_API_KEY", model["credential_env"]):
            raise ValueError("Gateway credential environment name must end in _API_KEY.")
    hashes = set()
    for developer, entry in data["developers"].items():
        _identifier(developer)
        if not isinstance(entry, dict) or set(entry) != {"token_sha256", "models", "monthly_calls", "monthly_tokens"}:
            raise ValueError("Invalid developer policy.")
        digest = entry["token_sha256"]
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest) or digest in hashes:
            raise ValueError("Invalid or duplicate developer credential digest.")
        hashes.add(digest)
        if (
            not isinstance(entry["models"], list)
            or not entry["models"]
            or any(not isinstance(m, str) or m not in data["models"] for m in entry["models"])
        ):
            raise ValueError("Invalid developer model allowlist.")
        _integer(entry["monthly_calls"])
        _integer(entry["monthly_tokens"])
    return data


class Ledger:
    """One durable SQLite file, owned by the gateway service, not the client."""

    def __init__(self, path: Path):
        self.path = path
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, month TEXT NOT NULL, developer TEXT NOT NULL, model TEXT NOT NULL,
                cost INTEGER NOT NULL, tokens INTEGER NOT NULL, state TEXT NOT NULL,
                input_tokens INTEGER, output_tokens INTEGER, created_at TEXT NOT NULL)""")
            db.execute("CREATE TABLE IF NOT EXISTS locks (id INTEGER PRIMARY KEY CHECK(id = 1))")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                timestamp TEXT NOT NULL, developer TEXT, model TEXT, outcome TEXT NOT NULL)""")

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def event(self, developer, model, outcome):
        with self.transaction() as db:
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (_now().isoformat(), developer, model, outcome))

    def reserve(self, request_id, developer, alias, policy, model, quota):
        now = _now()
        month = now.strftime("%Y-%m")
        tokens = model["input_token_reserve"] + model["max_output_tokens"]
        cost = (
            model["input_token_reserve"] * model["input_micros_per_token"]
            + model["max_output_tokens"] * model["output_micros_per_token"]
        )
        with self.transaction() as db:
            if db.execute("SELECT id FROM locks").fetchone():
                raise GatewayDenied(503, "accounting_locked")
            total = db.execute("SELECT COALESCE(SUM(cost),0) FROM requests WHERE month=?", (month,)).fetchone()[0]
            calls, used = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(tokens),0) FROM requests WHERE month=? AND developer=?",
                (month, developer),
            ).fetchone()
            if total + cost > policy["monthly_budget_micros_eur"]:
                raise GatewayDenied(429, "monthly_budget_exhausted")
            if calls >= quota["monthly_calls"] or used + tokens > quota["monthly_tokens"]:
                raise GatewayDenied(429, "developer_quota_exhausted")
            db.execute(
                "INSERT INTO requests VALUES (?,?,?,?,?,?,'reserved',NULL,NULL,?)",
                (request_id, month, developer, alias, cost, tokens, now.isoformat()),
            )

    def finish(self, request_id, model, usage=None):
        with self.transaction() as db:
            if usage is None:
                db.execute("UPDATE requests SET state='uncertain' WHERE id=? AND state='reserved'", (request_id,))
                db.execute("INSERT OR IGNORE INTO locks VALUES (1)")
                return
            input_tokens, output_tokens = usage
            cost = input_tokens * model["input_micros_per_token"] + output_tokens * model["output_micros_per_token"]
            excessive = input_tokens > model["input_token_reserve"] or output_tokens > model["max_output_tokens"]
            db.execute(
                "UPDATE requests SET state=?, cost=?, tokens=?, input_tokens=?, output_tokens=? WHERE id=? AND state='reserved'",
                (
                    "excessive" if excessive else "settled",
                    cost,
                    input_tokens + output_tokens,
                    input_tokens,
                    output_tokens,
                    request_id,
                ),
            )
            if excessive:
                db.execute("INSERT OR IGNORE INTO locks VALUES (1)")
        if excessive:
            raise GatewayDenied(503, "accounting_locked")


def _now():
    return datetime.now(timezone.utc)


def _usage(response):
    if not isinstance(response, dict) or not isinstance(response.get("usage"), dict):
        raise GatewayDenied(502, "invalid_provider_usage")
    usage = response["usage"]
    values = [usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")]
    if (
        any(type(v) is not int or not 0 <= v <= 1_000_000_000 for v in values)
        or values[0] <= 0
        or values[2] != values[0] + values[1]
    ):
        raise GatewayDenied(502, "invalid_provider_usage")
    return values[0], values[1]


class Gateway:
    def __init__(self, policy_path: Path, ledger: Ledger, provider):
        self.policy_path = policy_path
        self.ledger = ledger
        self.provider = provider

    def chat(self, authorization, body):
        developer = alias = None
        try:
            policy = load_policy(self.policy_path)
            if not isinstance(authorization, str) or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43,128}", authorization):
                raise GatewayDenied(401, "unauthorized")
            digest = hashlib.sha256(authorization[7:].encode()).hexdigest()
            for identity, entry in policy["developers"].items():
                if hmac.compare_digest(digest, entry["token_sha256"]):
                    developer = identity
            if developer is None:
                raise GatewayDenied(401, "unauthorized")
            quota = policy["developers"][developer]
            if not isinstance(body, dict) or set(body) != {"model", "messages"}:
                raise GatewayDenied(400, "invalid_request")
            if not isinstance(body["model"], str) or body["model"] not in quota["models"]:
                raise GatewayDenied(403, "model_denied")
            alias = body["model"]
            model = policy["models"][alias]
            messages = body["messages"]
            if (
                not isinstance(messages, list)
                or not 1 <= len(messages) <= 200
                or any(
                    not isinstance(msg, dict)
                    or set(msg) != {"role", "content"}
                    or msg["role"] not in ("system", "user", "assistant")
                    or not isinstance(msg["content"], str)
                    for msg in messages
                )
            ):
                raise GatewayDenied(400, "invalid_messages")
            messages = redact(messages, additional_secrets={"token": authorization[7:]})
            if len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) > model["max_input_bytes"]:
                raise GatewayDenied(413, "input_too_large")
            request_id = uuid.uuid4().hex
            self.ledger.reserve(request_id, developer, alias, policy, model, quota)
            try:
                response = self.provider(model, messages)
                usage = _usage(response)
            except Exception:
                self.ledger.finish(request_id, model)
                raise GatewayDenied(502, "provider_error") from None
            self.ledger.finish(request_id, model, usage)
            try:
                choice = response["choices"][0]
                if len(response["choices"]) != 1:
                    raise ValueError
                content = choice["message"]["content"]
                finish = choice["finish_reason"]
                if (
                    not isinstance(content, str)
                    or finish not in ("stop", "length", "content_filter")
                    or len(content.encode("utf-8")) > MAX_BODY
                ):
                    raise ValueError
            except (KeyError, IndexError, TypeError, ValueError):
                raise GatewayDenied(502, "invalid_provider_response") from None
            self.ledger.event(developer, alias, "success")
            return {
                "id": request_id,
                "model": alias,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": redact(content, additional_secrets={"token": authorization[7:]}),
                        },
                        "finish_reason": finish,
                    }
                ],
                "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)},
            }
        except GatewayDenied as exc:
            try:
                self.ledger.event(developer, alias, exc.code)
            except sqlite3.Error:
                raise GatewayDenied(503, "gateway_unavailable") from None
            raise
        except (OSError, ValueError, sqlite3.Error):
            raise GatewayDenied(503, "gateway_unavailable") from None
