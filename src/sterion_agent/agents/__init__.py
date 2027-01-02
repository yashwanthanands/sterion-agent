"""Agent implementations for Sterion."""

import copy
import importlib

from sterion_agent import Agent, Environment, Model
from sterion_agent.environments.policy import CommandPolicyError
from sterion_agent.models.policy import enterprise_mode_enabled
from sterion_agent.utils.audit import audit_event

_AGENT_MAPPING = {
    "default": "sterion_agent.agents.default.DefaultAgent",
    "interactive": "sterion_agent.agents.interactive.InteractiveAgent",
    "workflow": "sterion_agent.agents.workflow.WorkflowAgent",
}


def get_agent_class(spec: str) -> type[Agent]:
    full_path = _AGENT_MAPPING.get(spec, spec)
    if enterprise_mode_enabled() and full_path not in _AGENT_MAPPING.values():
        audit_event("policy.denied", category="agent")
        raise CommandPolicyError("Custom agents are not approved in enterprise mode.")
    try:
        module_name, class_name = full_path.rsplit(".", 1)
        module = importlib.import_module(module_name)
        return getattr(module, class_name)
    except (ValueError, ImportError, AttributeError):
        msg = f"Unknown agent type: {spec} (resolved to {full_path}, available: {_AGENT_MAPPING})"
        raise ValueError(msg)


def get_agent(model: Model, env: Environment, config: dict, *, default_type: str = "") -> Agent:
    config = copy.deepcopy(config)
    agent_class = get_agent_class(config.pop("agent_class", default_type))
    return agent_class(model, env, **config)
