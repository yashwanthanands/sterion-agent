import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
from wsgiref.simple_server import make_server

import pytest

from sterion_agent.gateway.server import create_app
from sterion_agent.gateway.service import Gateway, GatewayDenied, Ledger
from sterion_agent.models import get_model
from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel
from sterion_agent.models.policy import ModelPolicyError

A, B = "a" * 43, "b" * 43
BODY = {"model": "java", "messages": [{"role": "user", "content": "Fix the class"}]}


def response(input_tokens=10, output_tokens=5):
    return {
        "choices": [{"message": {"content": "Synthetic answer"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }


@pytest.fixture
def setup(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "policy.json"
    model = {
        "endpoint": "https://example.openai.azure.com",
        "deployment": "example",
        "api_version": "2025-01-01-preview",
        "credential_env": "AZURE_OPENAI_API_KEY",
        "max_input_bytes": 1024,
        "input_token_reserve": 3072,
        "max_output_tokens": 128,
        "input_micros_per_token": 2,
        "output_micros_per_token": 5,
    }
    policy = {
        "monthly_budget_micros_eur": 100_000_000,
        "models": {"java": model},
        "developers": {
            name: {
                "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                "models": ["java"],
                "monthly_calls": 3,
                "monthly_tokens": 10000,
            }
            for name, token in [("alice", A), ("bob", B)]
        },
    }
    path.write_text(json.dumps(policy))
    provider = Mock(return_value=response())
    ledger = tmp_path / "ledger.db"
    return path, ledger, policy, provider


def write(path, policy):
    path.write_text(json.dumps(policy))


def rows(path, query):
    with sqlite3.connect(path) as db:
        return db.execute(query).fetchall()


def test_success_persisted_and_no_content(setup):
    path, db, _, provider = setup
    gateway = Gateway(path, Ledger(db), provider)
    result = gateway.chat(
        "Bearer " + A, {"model": "java", "messages": [{"role": "user", "content": "password: synthetic-secret " + A}]}
    )
    assert result["choices"][0]["message"]["content"] == "Synthetic answer"
    messages = provider.call_args.args[1]
    assert "synthetic-secret" not in str(messages) and A not in str(messages)
    assert rows(db, "SELECT developer, cost, tokens, state FROM requests") == [("alice", 45, 15, "settled")]
    assert rows(db, "SELECT developer, model, outcome FROM events") == [("alice", "java", "success")]
    assert b"synthetic-secret" not in db.read_bytes() and A.encode() not in db.read_bytes()


@pytest.mark.parametrize(
    ("authorization", "body", "code"),
    [
        ("Bearer " + "x" * 43, BODY, "unauthorized"),
        ("Bearer " + A, BODY | {"model": "azure/private"}, "model_denied"),
        ("Bearer " + A, BODY | {"api_base": "https://evil.example"}, "invalid_request"),
        ("Bearer " + A, BODY | {"messages": [{"role": "tool", "content": "test"}]}, "invalid_messages"),
        ("Bearer " + A, BODY | {"messages": [{"role": "user", "content": "x" * 2000}]}, "input_too_large"),
    ],
)
def test_gateway_denies_before_provider(setup, authorization, body, code):
    path, db, _, provider = setup
    gateway = Gateway(path, Ledger(db), provider)
    with pytest.raises(GatewayDenied, match=code):
        gateway.chat(authorization, body)
    provider.assert_not_called()
    assert rows(db, "SELECT COUNT(*) FROM requests") == [(0,)]
    assert rows(db, "SELECT outcome FROM events") == [(code,)]


def test_shared_budget_across_restart(setup):
    path, db, policy, provider = setup
    policy["monthly_budget_micros_eur"] = 6800  # reserve 6784, actual 45
    write(path, policy)
    Gateway(path, Ledger(db), provider).chat("Bearer " + A, BODY)
    with pytest.raises(GatewayDenied, match="monthly_budget_exhausted"):
        Gateway(path, Ledger(db), provider).chat("Bearer " + B, BODY)
    assert provider.call_count == 1


def test_developer_quota_and_revocation(setup):
    path, db, policy, provider = setup
    policy["developers"]["alice"]["monthly_calls"] = 1
    write(path, policy)
    gateway = Gateway(path, Ledger(db), provider)
    gateway.chat("Bearer " + A, BODY)
    with pytest.raises(GatewayDenied, match="developer_quota_exhausted"):
        gateway.chat("Bearer " + A, BODY)
    gateway.chat("Bearer " + B, BODY)
    del policy["developers"]["bob"]
    write(path, policy)
    with pytest.raises(GatewayDenied, match="unauthorized"):
        gateway.chat("Bearer " + B, BODY)
    assert provider.call_count == 2


def test_token_quota_reserves_before_provider(setup):
    path, db, policy, provider = setup
    policy["developers"]["alice"]["monthly_tokens"] = 3199
    write(path, policy)
    with pytest.raises(GatewayDenied, match="developer_quota_exhausted"):
        Gateway(path, Ledger(db), provider).chat("Bearer " + A, BODY)
    provider.assert_not_called()


def test_atomic_concurrent_reservations(setup):
    path, db, policy, provider = setup
    policy["monthly_budget_micros_eur"] = 6800
    write(path, policy)
    started, release = threading.Event(), threading.Event()

    def delayed(*_):
        started.set()
        assert release.wait(5)
        return response()

    provider.side_effect = delayed
    first, second = Gateway(path, Ledger(db), provider), Gateway(path, Ledger(db), provider)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(first.chat, "Bearer " + A, BODY)
        try:
            assert started.wait(5)
            with pytest.raises(GatewayDenied, match="monthly_budget_exhausted"):
                second.chat("Bearer " + B, BODY)
            assert rows(db, "SELECT state FROM requests") == [("reserved",)]
        finally:
            release.set()
        assert pending.result()["usage"]["total_tokens"] == 15
    assert provider.call_count == 1


@pytest.mark.parametrize("bad", [None, response(4000, 5)])
def test_unknown_or_excessive_usage_locks_persistently(setup, bad):
    path, db, _, provider = setup
    provider.return_value = bad
    with pytest.raises(GatewayDenied):
        Gateway(path, Ledger(db), provider).chat("Bearer " + A, BODY)
    with pytest.raises(GatewayDenied, match="accounting_locked"):
        Gateway(path, Ledger(db), provider).chat("Bearer " + B, BODY)
    assert provider.call_count == 1
    assert rows(db, "SELECT state FROM requests")[0][0] in {"uncertain", "excessive"}


def test_actual_client_gateway_http(setup, monkeypatch):
    path, db, _, provider = setup
    app = create_app(path, db, provider=provider)
    with make_server("127.0.0.1", 0, app) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
            monkeypatch.setenv("STERION_GATEWAY_REQUIRED", "true")
            monkeypatch.setenv("STERION_GATEWAY_URL", f"http://127.0.0.1:{server.server_port}")
            monkeypatch.setenv("STERION_GATEWAY_TOKEN", A)
            monkeypatch.setenv("STERION_AUDIT_FILE", str(path.parent / "client-audit.jsonl"))
            model = get_model("gateway/java", {"context_window": 1000})
            assert model.context_window == 1000
            assert model.query_text(BODY["messages"])["content"] == "Synthetic answer"
            with pytest.raises(ModelPolicyError):
                get_model("azure/private")
            with pytest.raises(ModelPolicyError):
                LitellmTextbasedModel(model_name="gateway/java")
            with pytest.raises(ModelPolicyError):
                get_model("gateway/java", {"model_kwargs": {"api_key": "not-a-real-key"}})
            monkeypatch.setenv("STERION_GATEWAY_TOKEN", B)
            action_reply = response()
            action_reply["choices"][0]["message"]["content"] = "```sterion_bash_command\nsterion-build detect\n```"
            provider.return_value = action_reply
            assert model.query(BODY["messages"])["extra"]["actions"] == [{"command": "sterion-build detect"}]
            monkeypatch.setenv("STERION_GATEWAY_TOKEN", "x" * 43)
            with pytest.raises(ModelPolicyError):
                model.query_text(BODY["messages"])
            assert provider.call_count == 2
            assert A not in (path.parent / "client-audit.jsonl").read_text()
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_utc_month_and_token_rotation(setup, monkeypatch):
    from datetime import datetime, timezone

    path, db, policy, provider = setup
    policy["developers"]["alice"]["monthly_calls"] = 1
    write(path, policy)
    gateway = Gateway(path, Ledger(db), provider)
    monkeypatch.setattr("sterion_agent.gateway.service._now", lambda: datetime(2027, 1, 31, tzinfo=timezone.utc))
    gateway.chat("Bearer " + A, BODY)
    new_token = "c" * 43
    policy["developers"]["alice"]["token_sha256"] = hashlib.sha256(new_token.encode()).hexdigest()
    write(path, policy)
    with pytest.raises(GatewayDenied, match="developer_quota_exhausted"):
        gateway.chat("Bearer " + new_token, BODY)
    monkeypatch.setattr("sterion_agent.gateway.service._now", lambda: datetime(2027, 2, 1, tzinfo=timezone.utc))
    gateway.chat("Bearer " + new_token, BODY)
    assert rows(db, "SELECT month, developer FROM requests ORDER BY month") == [
        ("2027-01", "alice"),
        ("2027-02", "alice"),
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"monthly_budget_micros_eur": 100_000_001},
        {"monthly_budget_micros_eur": True},
        {"developers": {}},
    ],
)
def test_invalid_policy_fails_closed(setup, change):
    path, db, policy, provider = setup
    write(path, policy | change)
    with pytest.raises(GatewayDenied, match="gateway_unavailable"):
        Gateway(path, Ledger(db), provider).chat("Bearer " + A, BODY)
    provider.assert_not_called()


def test_azure_transport_uses_server_options_only(setup, monkeypatch):
    from sterion_agent.gateway.server import azure_chat

    _, _, policy, _ = setup
    model = policy["models"]["java"]
    synthetic_key = "synthetic-not-an-azure-credential"
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", synthetic_key)
    sdk = Mock()
    client = Mock()
    sdk.return_value.__enter__ = Mock(return_value=client)
    sdk.return_value.__exit__ = Mock(return_value=False)
    client.chat.completions.create.return_value.model_dump.return_value = response()
    monkeypatch.setattr("sterion_agent.gateway.server.AzureOpenAI", sdk)
    assert azure_chat(model, BODY["messages"]) == response()
    options = sdk.call_args.kwargs
    assert options["azure_endpoint"] == model["endpoint"]
    assert options["api_key"] == synthetic_key and options["max_retries"] == 0
    options["http_client"].close()
    client.chat.completions.create.assert_called_once_with(
        model=model["deployment"],
        messages=BODY["messages"],
        max_completion_tokens=128,
        stream=False,
    )
