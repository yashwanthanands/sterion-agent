"""Opt-in, fail-closed model selection and endpoint policy."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from sterion_agent.utils.audit import audit_denials

SUPPORTED_PROVIDERS = frozenset({"azure", "azure_ai", "hosted_vllm", "ollama", "ollama_chat"})
_ALLOWED_ADAPTERS = {
    "litellm": "sterion_agent.models.litellm_model.LitellmModel",
    "litellm_textbased": "sterion_agent.models.litellm_textbased_model.LitellmTextbasedModel",
    "litellm_response": "sterion_agent.models.litellm_response_model.LitellmResponseModel",
}
_SAFE_KWARGS = frozenset(
    {
        "api_base",
        "api_key",
        "api_version",
        "azure_ad_token",
        "temperature",
        "top_p",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "timeout",
        "num_retries",
        "stop",
        "frequency_penalty",
        "presence_penalty",
        "seed",
        "reasoning_effort",
        "drop_params",
        "tool_choice",
    }
)


class ModelPolicyError(ValueError):
    """Model access denied by the enterprise policy."""


def enterprise_mode_enabled() -> bool:
    value = os.getenv("STERION_ENTERPRISE_MODE", "").strip().lower()
    if value in {"", "0", "false", "no", "off"}:
        return False
    if value in {"1", "true", "yes", "on"}:
        return True
    raise ModelPolicyError("Invalid STERION_ENTERPRISE_MODE setting.")


def gateway_required() -> bool:
    value = os.getenv("STERION_GATEWAY_REQUIRED", "").strip().lower()
    if value in {"", "0", "false", "no", "off"}:
        return False
    if value in {"1", "true", "yes", "on"}:
        return True
    raise ModelPolicyError("Invalid STERION_GATEWAY_REQUIRED setting.")


@audit_denials(ModelPolicyError, "model")
def enforce_adapter(adapter: str) -> None:
    gateway_adapter = "sterion_agent.models.gateway_model.GatewayModel"
    if gateway_required():
        if (
            not enterprise_mode_enabled()
            or not isinstance(adapter, str)
            or adapter not in {"", "gateway", gateway_adapter}
        ):
            raise ModelPolicyError("Gateway mode requires enterprise mode and the gateway adapter.")
        return
    if isinstance(adapter, str) and adapter in {"gateway", gateway_adapter}:
        raise ModelPolicyError("Gateway adapter requires STERION_GATEWAY_REQUIRED.")
    if enterprise_mode_enabled() and (
        not isinstance(adapter, str) or adapter not in {"", *_ALLOWED_ADAPTERS, *_ALLOWED_ADAPTERS.values()}
    ):
        raise ModelPolicyError("Model adapter is not approved in enterprise mode.")


def enforce_model_instance(model) -> None:
    enforce_adapter(f"{type(model).__module__}.{type(model).__name__}")


def _approved_model_name(name) -> bool:
    if not isinstance(name, str):
        return False
    provider, separator, model = name.partition("/")
    return bool(
        separator
        and provider in SUPPORTED_PROVIDERS
        and model
        and not any(char.isspace() or char in "*?[]%\\#" for char in name)
        and all(part not in {"", ".", ".."} for part in model.split("/"))
    )


def _endpoint(value, provider: str) -> str:
    if not isinstance(value, str) or not value or any(char.isspace() or ord(char) < 32 for char in value):
        raise ModelPolicyError("Invalid approved model endpoint.")
    try:
        url = urlsplit(value)
        port = url.port  # validate the port syntax/range
    except ValueError:
        raise ModelPolicyError("Invalid approved model endpoint.") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or "?" in value
        or "#" in value
        or any(char in value for char in ("\\", "%", "*"))
        or any(part in {".", ".."} for part in url.path.split("/"))
        or port == 0
    ):
        raise ModelPolicyError("Invalid approved model endpoint.")
    if url.scheme == "http" and (
        provider in {"azure", "azure_ai"} or url.hostname not in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ModelPolicyError("Approved remote and Azure endpoints must use HTTPS.")
    return value.rstrip("/")


class _PolicyLoader(yaml.SafeLoader):
    """Reject ambiguous YAML mappings rather than silently accepting the last key."""

    def construct_mapping(self, node, deep=False):
        for key_node, _ in node.value:
            if key_node.tag != "tag:yaml.org,2002:str":
                raise ModelPolicyError("Invalid enterprise model policy mapping key.")
        keys = [key_node.value for key_node, _ in node.value]
        if len(keys) != len(set(keys)):
            raise ModelPolicyError("Duplicate enterprise model policy mapping key.")
        return super().construct_mapping(node, deep=deep)


def _load_policy() -> dict[str, str]:
    path = os.getenv("STERION_MODEL_POLICY_FILE")
    if not path:
        raise ModelPolicyError("Enterprise mode requires STERION_MODEL_POLICY_FILE.")
    try:
        policy = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_PolicyLoader)
    except (OSError, UnicodeError, yaml.YAMLError):
        raise ModelPolicyError("Enterprise model policy could not be loaded.") from None
    if not isinstance(policy, dict) or set(policy) != {"models"} or not isinstance(policy["models"], list):
        raise ModelPolicyError("Invalid enterprise model policy structure.")
    approved = {}
    for entry in policy["models"]:
        if not isinstance(entry, dict) or set(entry) != {"model_name", "api_base"}:
            raise ModelPolicyError("Invalid enterprise model policy entry.")
        name = entry["model_name"]
        if not _approved_model_name(name) or name in approved:
            raise ModelPolicyError("Invalid or duplicate approved model identifier.")
        approved[name] = _endpoint(entry["api_base"], name.partition("/")[0])
    return approved


@audit_denials(ModelPolicyError, "model")
def enforce_request(model_name: str, kwargs: dict) -> dict:
    """Return request kwargs bound to the approved endpoint; never return credentials in errors."""
    if gateway_required():
        if (
            not enterprise_mode_enabled()
            or not isinstance(model_name, str)
            or not re.fullmatch(r"gateway/[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", model_name)
        ):
            raise ModelPolicyError("Only gateway model aliases are permitted in gateway mode.")
        if (
            not isinstance(kwargs, dict)
            or set(kwargs) - {"drop_params"}
            or ("drop_params" in kwargs and type(kwargs["drop_params"]) is not bool)
        ):
            raise ModelPolicyError("Gateway mode does not accept client routing, credentials or model options.")
        return {"api_base": _endpoint(os.getenv("STERION_GATEWAY_URL"), "gateway")}
    if not enterprise_mode_enabled():
        return kwargs
    approved = _load_policy()
    if not _approved_model_name(model_name) or model_name not in approved:
        raise ModelPolicyError("Model is not approved in enterprise mode.")
    if not isinstance(kwargs, dict) or set(kwargs) - _SAFE_KWARGS:
        raise ModelPolicyError("Request contains unsupported enterprise routing or model options.")
    for key, value in kwargs.items():
        if value is None or isinstance(value, (str, int, float, bool)):
            continue
        if key == "stop" and isinstance(value, list) and all(isinstance(item, str) for item in value):
            continue
        raise ModelPolicyError("Request contains an unsupported enterprise option value.")
    endpoint = approved[model_name]
    if "api_base" in kwargs and _endpoint(kwargs["api_base"], model_name.partition("/")[0]) != endpoint:
        raise ModelPolicyError("Requested endpoint is not approved for this model.")
    return {**kwargs, "api_base": endpoint}


@audit_denials(ModelPolicyError, "model")
def deny_unmanaged_adapter() -> None:
    if enterprise_mode_enabled():
        raise ModelPolicyError("Model adapter is not approved in enterprise mode.")
