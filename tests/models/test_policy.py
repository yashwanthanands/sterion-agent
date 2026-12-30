"""Offline tests for approved model and endpoint enforcement."""

from unittest.mock import MagicMock

import litellm
import pytest
import yaml

from sterion_agent.models import get_model, get_model_class
from sterion_agent.models.litellm_model import LitellmModel
from sterion_agent.models.litellm_response_model import LitellmResponseModel
from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel
from sterion_agent.models.openrouter_model import OpenRouterModel
from sterion_agent.models.policy import ModelPolicyError, enforce_model_instance, enforce_request
from sterion_agent.models.portkey_model import PortkeyModel
from sterion_agent.models.requesty_model import RequestyModel

AZURE_MODEL = "azure/example-deployment"
AZURE_ENDPOINT = "https://example.openai.azure.com"
APPROVED = {
    AZURE_MODEL: AZURE_ENDPOINT,
    "azure_ai/example": "https://example.services.ai.azure.com/models",
    "hosted_vllm/org/model": "https://models.example.org/v1",
    "ollama/qwen2.5-coder": "http://127.0.0.1:11434",
    "ollama_chat/qwen2.5-coder": "http://localhost:11434",
}


@pytest.fixture(autouse=True)
def offline_transport(monkeypatch):
    monkeypatch.delenv("STERION_ENTERPRISE_MODE", raising=False)
    monkeypatch.delenv("STERION_MODEL_POLICY_FILE", raising=False)
    completion = MagicMock()
    responses = MagicMock()
    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(litellm, "responses", responses)
    return completion, responses


@pytest.fixture
def enterprise(monkeypatch, tmp_path):
    path = tmp_path / "approved-models.yaml"
    path.write_text(yaml.safe_dump({"models": [{"model_name": k, "api_base": v} for k, v in APPROVED.items()]}))
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(path))
    return path


def test_non_enterprise_keeps_existing_options(monkeypatch):
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", "/nonexistent")
    options = {"fallbacks": ["any/model"]}
    assert enforce_request("openai/gpt-5-mini", options) is options
    assert get_model_class("any/model", "deterministic").__name__ == "DeterministicModel"


@pytest.mark.parametrize(("model", "endpoint"), APPROVED.items())
def test_exact_approved_model_and_endpoint(enterprise, model, endpoint):
    assert enforce_request(model, {"temperature": 0}) == {"temperature": 0, "api_base": endpoint}
    assert get_model(model).config.model_name == model


@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-5-mini",
        "anthropic/claude",
        "azure/unapproved",
        "AZURE/example-deployment",
        "example-deployment",
        "ollama/elsewhere",
    ],
)
def test_unapproved_model_denied(enterprise, model, offline_transport):
    with pytest.raises(ModelPolicyError, match="not approved"):
        get_model(model)
    for transport in offline_transport:
        transport.assert_not_called()


@pytest.mark.parametrize("adapter", ["openrouter", "portkey", "requesty", "deterministic", "untrusted.module.Model"])
def test_factory_denies_unmanaged_adapters(enterprise, adapter):
    with pytest.raises(ModelPolicyError, match="adapter"):
        get_model(AZURE_MODEL, {"model_class": adapter})


@pytest.mark.parametrize("adapter", [OpenRouterModel, PortkeyModel, RequestyModel])
def test_direct_unmanaged_model_denied(enterprise, adapter):
    with pytest.raises(ModelPolicyError, match="adapter"):
        adapter(model_name=AZURE_MODEL)


def test_custom_model_instance_denied(enterprise):
    with pytest.raises(ModelPolicyError, match="adapter"):
        enforce_model_instance(object())


@pytest.mark.parametrize(("adapter", "index"), [(LitellmModel, 0), (LitellmTextbasedModel, 0), (LitellmResponseModel, 1)])
def test_transport_receives_approved_endpoint_and_existing_credentials(enterprise, offline_transport, adapter, index):
    model = adapter(model_name=AZURE_MODEL, model_kwargs={"api_key": "fake-unit-test-key", "api_version": "2024-10-21"})
    model._query([{"role": "user", "content": "test"}])
    kwargs = offline_transport[index].call_args.kwargs
    assert kwargs["model"] == AZURE_MODEL
    assert kwargs["api_base"] == AZURE_ENDPOINT
    assert kwargs["api_key"] == "fake-unit-test-key"
    assert kwargs["api_version"] == "2024-10-21"


@pytest.mark.parametrize(
    "override",
    [
        {"api_base": "https://unapproved.example.org"},
        {"base_url": "https://unapproved.example.org"},
        {"model": "openai/gpt-5-mini"},
        {"custom_llm_provider": "openai"},
        {"fallbacks": ["openai/gpt-5-mini"]},
        {"model_list": []},
        {"extra_body": {"model": "openai/gpt-5-mini"}},
        {"client": object()},
        {"extra_headers": {"Authorization": "secret-unit-test-value"}},
    ],
)
def test_request_rejects_routing_overrides(enterprise, offline_transport, override):
    model = LitellmModel(model_name=AZURE_MODEL)
    with pytest.raises(ModelPolicyError) as error:
        model._query([], **override)
    assert "secret-unit-test-value" not in str(error.value)
    for transport in offline_transport:
        transport.assert_not_called()


def test_denial_is_not_retried_after_policy_revocation(enterprise, offline_transport, monkeypatch):
    model = LitellmModel(model_name=AZURE_MODEL)
    enterprise.write_text("models: []\n")
    original = model._query
    spy = MagicMock(wraps=original)
    monkeypatch.setattr(model, "_query", spy)
    with pytest.raises(ModelPolicyError, match="not approved"):
        model.query([])
    spy.assert_called_once()
    offline_transport[0].assert_not_called()


def test_existing_model_cannot_bypass_enabled_policy(enterprise, monkeypatch, offline_transport):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "false")
    model = LitellmModel(model_name="openai/gpt-5-mini")
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
    with pytest.raises(ModelPolicyError):
        model._query([])
    offline_transport[0].assert_not_called()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "models: [",
        "models: {}",
        "models: []\nmodels: []",
        "models: [{model_name: 'azure/*', api_base: 'https://example.org'}]",
        "models: [{model_name: 'openai/gpt-5-mini', api_base: 'https://example.org'}]",
        "models: [{model_name: 'azure/example-deployment', api_base: 'http://localhost'}]",
        "models: [{model_name: 'ollama/x', api_base: 'http://remote.example.org'}]",
        "models: [{model_name: 'azure/example-deployment', api_base: 'https://user:password@example.org'}]",
        "models: [{model_name: 'azure/example-deployment', api_base: 'https://example.org?token=secret'}]",
    ],
)
def test_invalid_policy_fails_closed(enterprise, content):
    enterprise.write_text(content)
    with pytest.raises(ModelPolicyError) as error:
        enforce_request(AZURE_MODEL, {})
    assert "password" not in str(error.value) and "token=secret" not in str(error.value)


def test_duplicate_model_denied(enterprise):
    enterprise.write_text(yaml.safe_dump({"models": [{"model_name": AZURE_MODEL, "api_base": AZURE_ENDPOINT}] * 2}))
    with pytest.raises(ModelPolicyError, match="duplicate"):
        enforce_request(AZURE_MODEL, {})


def test_missing_policy_fails_closed(enterprise, monkeypatch):
    enterprise.unlink()
    with pytest.raises(ModelPolicyError, match="could not be loaded"):
        enforce_request(AZURE_MODEL, {})
    monkeypatch.delenv("STERION_MODEL_POLICY_FILE")
    with pytest.raises(ModelPolicyError, match="requires"):
        enforce_request(AZURE_MODEL, {})


def test_invalid_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "tru")
    with pytest.raises(ModelPolicyError, match="Invalid STERION_ENTERPRISE_MODE"):
        enforce_request(AZURE_MODEL, {})
