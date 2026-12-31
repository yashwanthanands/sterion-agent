"""Offline budget reservations, request limits and accounting tests."""

import concurrent.futures
import json
from decimal import Decimal
from unittest.mock import Mock

import litellm
import pytest

from sterion_agent.models import budget
from sterion_agent.models.budget import BudgetError, BudgetSettings, EnterpriseBudget
from sterion_agent.models.litellm_model import LitellmModel
from sterion_agent.models.litellm_response_model import LitellmResponseModel
from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel
from sterion_agent.utils.audit import audited_model_call


@pytest.fixture
def managed(tmp_path, monkeypatch):
    for key in (
        "STERION_ENTERPRISE_CALL_LIMIT",
        "STERION_ENTERPRISE_COST_LIMIT_USD",
        "STERION_ENTERPRISE_REQUEST_RESERVE_USD",
        "STERION_ENTERPRISE_MAX_OUTPUT_TOKENS",
        "STERION_WORKSPACE_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
    monkeypatch.setenv("STERION_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    model_policy = tmp_path / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))
    state = EnterpriseBudget()
    monkeypatch.setattr(budget, "GLOBAL_ENTERPRISE_BUDGET", state)
    return state, tmp_path / "audit.jsonl"


def test_call_limit_before_transport_across_adapters(managed, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_CALL_LIMIT", "3")
    completion = Mock(return_value={})
    responses = Mock(return_value={})
    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(litellm, "responses", responses)
    for cls in (LitellmModel, LitellmResponseModel, LitellmTextbasedModel):
        cls(model_name="azure/example")._query([])
    with pytest.raises(BudgetError, match="request limit"):
        LitellmModel(model_name="azure/example").query([])
    assert completion.call_count == 2 and responses.call_count == 1
    assert completion.call_args.kwargs["num_retries"] == completion.call_args.kwargs["max_retries"] == 0
    assert managed[0].attempts == 3
    assert "budget.denied" in managed[1].read_text()


def test_cost_reservation_settlement_and_denial(managed, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_COST_LIMIT_USD", "1.00")
    monkeypatch.setenv("STERION_ENTERPRISE_REQUEST_RESERVE_USD", "0.60")
    monkeypatch.setattr(litellm, "completion_cost", Mock(return_value=0.4))
    transport = Mock(return_value={"usage": {"total_tokens": 4}})
    audited_model_call(transport, model="azure/example")
    audited_model_call(transport, model="azure/example")
    with pytest.raises(BudgetError, match="Insufficient"):
        audited_model_call(transport, model="azure/example")
    state, path = managed
    assert transport.call_count == 2 and state.spent == Decimal("0.8") and state.reserved == 0
    settled = [json.loads(line) for line in path.read_text().splitlines() if '"budget.settled"' in line]
    assert settled[-1]["charged_usd"] == "0.8"
    assert settled[-1]["actual_cost_usd"] == "0.4"


@pytest.mark.parametrize("cost", [None, 0, float("nan"), 0.9])
def test_uncertain_or_excessive_cost_blocks_future_transport(managed, monkeypatch, cost):
    monkeypatch.setenv("STERION_ENTERPRISE_COST_LIMIT_USD", "2")
    monkeypatch.setenv("STERION_ENTERPRISE_REQUEST_RESERVE_USD", "0.5")
    monkeypatch.setattr(litellm, "completion_cost", Mock(return_value=cost))
    transport = Mock(return_value={})
    with pytest.raises(BudgetError, match="cost was unknown or exceeded"):
        audited_model_call(transport, model="azure/example")
    with pytest.raises(BudgetError, match="accounting is blocked"):
        audited_model_call(transport, model="azure/example")
    assert managed[0].blocked and managed[0].spent >= Decimal("0.5")
    transport.assert_called_once()


def test_failed_request_counts_and_retains_reserve(managed, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_COST_LIMIT_USD", "1")
    monkeypatch.setenv("STERION_ENTERPRISE_REQUEST_RESERVE_USD", "0.6")
    transport = Mock(side_effect=RuntimeError("private-provider-error"))
    with pytest.raises(RuntimeError, match="private-provider-error"):
        audited_model_call(transport, model="azure/example")
    with pytest.raises(BudgetError, match="Insufficient"):
        audited_model_call(transport, model="azure/example")
    assert managed[0].spent == Decimal("0.6") and managed[0].attempts == 1
    assert "private-provider-error" not in managed[1].read_text()
    transport.assert_called_once()


def test_concurrent_reservations_cannot_oversubscribe():
    state = EnterpriseBudget()
    settings = BudgetSettings(cost_limit=Decimal("1"), reserve=Decimal("0.6"))

    def try_reserve(_):
        try:
            return state.begin(settings)
        except BudgetError:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        reservations = list(pool.map(try_reserve, range(8)))
    assert reservations.count(Decimal("0.6")) == 1 and state.reserved == Decimal("0.6")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("STERION_ENTERPRISE_CALL_LIMIT", "0"),
        ("STERION_ENTERPRISE_CALL_LIMIT", "bad"),
        ("STERION_ENTERPRISE_COST_LIMIT_USD", "NaN"),
        ("STERION_ENTERPRISE_REQUEST_RESERVE_USD", "0.5"),
        ("STERION_ENTERPRISE_COST_LIMIT_USD", "1"),
        ("STERION_ENTERPRISE_MAX_OUTPUT_TOKENS", "-1"),
    ],
)
def test_invalid_config_fails_before_transport(managed, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    transport = Mock()
    with pytest.raises(BudgetError):
        audited_model_call(transport, model="azure/example")
    transport.assert_not_called()


def test_output_cap_and_policy_change(managed, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_MAX_OUTPUT_TOKENS", "64")
    transport = Mock(return_value={})
    audited_model_call(transport, model="azure/example", messages=[])
    assert transport.call_args.kwargs["max_tokens"] == 64 and transport.call_args.kwargs["drop_params"] is False
    audited_model_call(transport, model="azure/example", input=[])
    assert transport.call_args.kwargs["max_output_tokens"] == 64
    for options in (
        {"max_tokens": 65},
        {"max_tokens": True},
        {"max_tokens": 4, "max_completion_tokens": 4},
        {"max_output_tokens": 2},
    ):
        with pytest.raises(BudgetError):
            audited_model_call(transport, model="azure/example", messages=[], **options)
    monkeypatch.setenv("STERION_ENTERPRISE_MAX_OUTPUT_TOKENS", "128")
    with pytest.raises(BudgetError, match="settings changed"):
        audited_model_call(transport, model="azure/example")
    assert transport.call_count == 2


def test_non_enterprise_does_not_apply_budget(managed, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "false")
    monkeypatch.setenv("STERION_ENTERPRISE_CALL_LIMIT", "invalid")
    transport = Mock(return_value={})
    audited_model_call(transport, model="openai/gpt-5-mini", max_tokens=100)
    transport.assert_called_once_with(model="openai/gpt-5-mini", max_tokens=100)
    assert managed[0].attempts == 0 and not managed[1].exists()


def test_enterprise_pricing_registry_must_be_managed(managed, monkeypatch, tmp_path):
    registry = tmp_path / "registry.json"
    registry.write_text("{}")
    monkeypatch.delenv("LITELLM_MODEL_REGISTRY_PATH", raising=False)
    with pytest.raises(BudgetError, match="administrator-configured"):
        LitellmModel(model_name="azure/example", litellm_model_registry=registry)
    monkeypatch.setenv("LITELLM_MODEL_REGISTRY_PATH", str(registry))
    assert (
        LitellmModel(model_name="azure/example", litellm_model_registry=registry).config.litellm_model_registry
        == registry
    )
    monkeypatch.setenv("STERION_WORKSPACE_ROOT", str(tmp_path))
    # Keep the audit file outside the simulated workspace so that the registry guard is exercised.
    monkeypatch.setenv("STERION_AUDIT_FILE", str(tmp_path.parent / f"audit-{tmp_path.name}.jsonl"))
    with pytest.raises(BudgetError, match="outside the workspace"):
        LitellmModel(model_name="azure/example", litellm_model_registry=registry)
