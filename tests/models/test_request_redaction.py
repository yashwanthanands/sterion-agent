"""No credential-bearing content leaves built-in model transport boundaries."""

import json
from unittest.mock import Mock

import litellm
import pytest
import requests

from sterion_agent.models.litellm_model import LitellmModel
from sterion_agent.models.litellm_response_model import LitellmResponseModel
from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel
from sterion_agent.models.openrouter_model import OpenRouterModel
from sterion_agent.models.openrouter_response_model import OpenRouterResponseModel
from sterion_agent.models.openrouter_textbased_model import OpenRouterTextbasedModel
from sterion_agent.models.portkey_model import PortkeyModel
from sterion_agent.models.portkey_response_model import PortkeyResponseAPIModel
from sterion_agent.models.requesty_model import RequestyModel
from sterion_agent.utils.security import REDACTED, redact_model_payload


@pytest.mark.parametrize(
    ("adapter", "transport_name", "field"),
    [
        (LitellmModel, "completion", "messages"),
        (LitellmTextbasedModel, "completion", "messages"),
        (LitellmResponseModel, "responses", "input"),
    ],
)
@pytest.mark.parametrize("enterprise", [False, True])
def test_litellm_transport_preserves_auth_and_redacts_content(
    adapter, transport_name, field, enterprise, tmp_path, monkeypatch
):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", str(enterprise).lower())
    policy = tmp_path / "models.yaml"
    policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(policy))
    monkeypatch.setenv("STERION_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    transport = Mock(return_value={})
    monkeypatch.setattr(litellm, transport_name, transport)
    auth = "fake-request-auth-value"
    message = [{"role": "user", "content": f"password: fake-direct-password\n{auth}"}]
    model = adapter(model_name="azure/example", model_kwargs={"api_key": auth})
    model._query(message)
    sent = transport.call_args.kwargs
    assert sent["api_key"] == auth
    assert sent[field][0]["content"] == f"password: {REDACTED}\n{REDACTED}"
    assert "fake-direct-password" in message[0]["content"]
    assert model.config.model_kwargs["api_key"] == auth


@pytest.mark.parametrize(
    ("adapter", "field", "env_key"),
    [
        (OpenRouterModel, "messages", "OPENROUTER_API_KEY"),
        (OpenRouterTextbasedModel, "messages", "OPENROUTER_API_KEY"),
        (OpenRouterResponseModel, "input", "OPENROUTER_API_KEY"),
        (RequestyModel, "messages", "REQUESTY_API_KEY"),
    ],
)
def test_http_adapter_redacts_request_not_headers(adapter, field, env_key, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "false")
    monkeypatch.setenv(env_key, "fake-http-auth-value")
    transport = Mock()
    transport.return_value.json.return_value = {}
    monkeypatch.setattr(requests, "post", transport)
    adapter(model_name="example/model")._query([{"role": "user", "content": "client-secret: fake-http-client"}])
    sent = transport.call_args.kwargs
    assert sent["headers"]["Authorization"] == "Bearer fake-http-auth-value"
    assert json.loads(sent["data"])[field][0]["content"] == f"client-secret: {REDACTED}"


@pytest.mark.parametrize(
    ("adapter", "module", "field"),
    [
        (PortkeyModel, "sterion_agent.models.portkey_model.Portkey", "messages"),
        (PortkeyResponseAPIModel, "sterion_agent.models.portkey_response_model.Portkey", "input"),
    ],
)
def test_portkey_adapter_redacts_request(adapter, module, field, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "false")
    monkeypatch.setenv("PORTKEY_API_KEY", "fake-portkey-auth-value")
    client_factory = Mock()
    monkeypatch.setattr(module, client_factory)
    model = adapter(model_name="example/model")
    model._query([{"role": "user", "content": "DB_PASS=fake-portkey-password"}])
    transport = model.client.chat.completions.create if field == "messages" else model.client.responses.create
    assert transport.call_args.kwargs[field][0]["content"] == f"DB_PASS={REDACTED}"
    assert client_factory.call_args.kwargs["api_key"] == "fake-portkey-auth-value"


def test_payload_overrides_and_auth_fields_remain_separate():
    payload = {
        "api_key": "fake-extra-auth",
        "extra_body": {"input": "password: fake-body-password", "api_key": "fake-inner-auth"},
        "instructions": "fake-extra-auth",
    }
    result = redact_model_payload(payload)
    assert result["api_key"] == payload["api_key"]
    assert result["extra_body"]["api_key"] == payload["extra_body"]["api_key"]
    assert result["extra_body"]["input"] == f"password: {REDACTED}"
    assert result["instructions"] == REDACTED
