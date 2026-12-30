"""Environment implementations for Sterion."""

import copy
import importlib

from sterion_agent import Environment
from sterion_agent.environments.policy import ENTERPRISE_CLASS, deny_unmanaged_environment
from sterion_agent.models.policy import enterprise_mode_enabled
from sterion_agent.utils.security import register_secrets

_ENVIRONMENT_MAPPING = {
    "enterprise": ENTERPRISE_CLASS,
    "docker": "sterion_agent.environments.docker.DockerEnvironment",
    "singularity": "sterion_agent.environments.singularity.SingularityEnvironment",
    "local": "sterion_agent.environments.local.LocalEnvironment",
    "swerex_docker": "sterion_agent.environments.extra.swerex_docker.SwerexDockerEnvironment",
    "swerex_modal": "sterion_agent.environments.extra.swerex_modal.SwerexModalEnvironment",
    "bubblewrap": "sterion_agent.environments.extra.bubblewrap.BubblewrapEnvironment",
    "contree": "sterion_agent.environments.extra.contree.ContreeEnvironment",
}


def get_environment_class(spec: str) -> type[Environment]:
    if enterprise_mode_enabled():
        if spec in ("", "local", "sterion_agent.environments.local.LocalEnvironment", "enterprise", ENTERPRISE_CLASS):
            spec = "enterprise"
        else:
            deny_unmanaged_environment()
    full_path = _ENVIRONMENT_MAPPING.get(spec, spec)
    try:
        module_name, class_name = full_path.rsplit(".", 1)
        module = importlib.import_module(module_name)
        return getattr(module, class_name)
    except (ValueError, ImportError, AttributeError):
        msg = f"Unknown environment type: {spec} (resolved to {full_path}, available: {_ENVIRONMENT_MAPPING})"
        raise ValueError(msg)


def get_environment(config: dict, *, default_type: str = "") -> Environment:
    register_secrets(config)
    config = copy.deepcopy(config)
    environment_class = config.pop("environment_class", default_type)
    return get_environment_class(environment_class)(**config)
