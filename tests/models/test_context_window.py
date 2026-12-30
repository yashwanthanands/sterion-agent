import json

import pytest

from sterion_agent.models.extra.roulette import RouletteModel
from sterion_agent.models.litellm_model import LitellmModel
from sterion_agent.models.openrouter_model import OpenRouterModel
from sterion_agent.models.portkey_model import PortkeyModel
from sterion_agent.models.portkey_response_model import PortkeyResponseAPIModel
from sterion_agent.models.requesty_model import RequestyModel

PORTKEY_KWARGS = {"model_name": "@provider/model", "litellm_model_name_override": "sterion-test-model"}


@pytest.mark.parametrize(
    ("model_class", "kwargs"),
    [
        (LitellmModel, {"model_name": "sterion-test-model"}),
        (PortkeyModel, PORTKEY_KWARGS),
        (PortkeyResponseAPIModel, PORTKEY_KWARGS),
    ],
)
def test_registry_context_window(tmp_path, monkeypatch, model_class, kwargs):
    monkeypatch.setenv("PORTKEY_API_KEY", "test-key")
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "sterion-test-model": {"max_input_tokens": 1234, "litellm_provider": "openai", "mode": "chat"},
                "sterion-no-window-model": {"input_cost_per_token": 0, "litellm_provider": "openai", "mode": "chat"},
            }
        )
    )
    assert model_class(**kwargs, litellm_model_registry=registry).context_window == 1234
    assert model_class(**kwargs, context_window=99).context_window == 99
    for model_name in ["sterion-unknown-model", "sterion-no-window-model"]:
        with pytest.raises(ValueError, match="model.context_window"):
            model_class(model_name=model_name).context_window


@pytest.mark.parametrize(
    ("model_class", "model_name", "context_window"),
    [
        (OpenRouterModel, "openai/gpt-5", 272_000),  # max prompt tokens, less than the 400k context length
        (RequestyModel, "openai/gpt-4o-mini", 128_000),
    ],
)
def test_api_context_window(model_class, model_name, context_window, monkeypatch):
    """Exercise model metadata parsing using offline provider responses."""
    from unittest.mock import Mock

    response = Mock()
    response.json.side_effect = [
        {"data": {"endpoints": [{"max_prompt_tokens": context_window, "context_length": 400_000}]}}
        if model_class is OpenRouterModel
        else {"data": [{"id": model_name, "context_window": context_window}]},
        {"data": {"endpoints": []}} if model_class is OpenRouterModel else {"data": []},
    ]
    get = Mock(return_value=response)
    monkeypatch.setattr("requests.get", get)
    assert model_class(model_name=model_name).context_window == context_window
    assert model_class(model_name=model_name, context_window=99).context_window == 99
    with pytest.raises(ValueError, match="model.context_window"):
        model_class(model_name="sterion/unknown-model").context_window
    assert get.call_count == 2


def test_roulette_context_window():
    model_kwargs = [
        {"model_name": "a", "model_class": "deterministic", "outputs": [], "context_window": 300},
        {
            "model_name": "b",
            "model_class": "sterion_agent.models.test_models.DeterministicResponseAPIToolcallModel",
            "outputs": [],
        },
    ]
    assert RouletteModel(model_kwargs=model_kwargs).context_window == 300
