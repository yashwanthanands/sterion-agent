import json
import logging
import os
import sys
from pathlib import Path

import pytest

from sterion_agent.agents.default import DefaultAgent
from sterion_agent.environments.local import LocalEnvironment
from sterion_agent.models.test_models import DeterministicModel
from sterion_agent.run.utilities import config
from sterion_agent.utils.log import add_file_handler
from sterion_agent.utils.security import REDACTED, is_sensitive_name, redact, register_secrets, safe_command_env


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("OPENAI_API_KEY", True),
        ("AZURE_OPENAI_API_KEY", True),
        ("AZURE_CLIENT_SECRET", True),
        ("AWS_ACCESS_KEY_ID", True),
        ("GH_TOKEN", True),
        ("apiKey", True),
        ("Authorization", True),
        ("PASSWORD", True),
        ("max_tokens", False),
        ("api_key_name", False),
        ("PATH", False),
        ("STERION_MODEL_NAME", False),
    ],
)
def test_sensitive_name(key, expected):
    assert is_sensitive_name(key) is expected


def test_recursive_redaction_and_idempotence(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "synthetic-provider-credential")
    register_secrets({"model_kwargs": {"api_key": "synthetic-inline-credential"}})
    data = {
        "headers": {"Authorization": "Bearer synthetic-header-credential"},
        "messages": ["synthetic-provider-credential", "synthetic-inline-credential", "password=secret123"],
        "model_kwargs": {"api_key": "synthetic-inline-credential", "max_tokens": 200},
        "normal": "ordinary text",
    }
    result = redact(data)
    assert all(
        s not in json.dumps(result)
        for s in (
            "synthetic-provider-credential",
            "synthetic-inline-credential",
            "synthetic-header-credential",
            "secret123",
        )
    )
    assert result["model_kwargs"] == {"api_key": REDACTED, "max_tokens": 200}
    assert result["normal"] == "ordinary text"
    assert result == redact(result)
    assert data["model_kwargs"]["api_key"] == "synthetic-inline-credential"


def test_safe_environment_removes_explicit_and_aliased_credentials(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "synthetic-provider-credential")
    candidate = {
        "AZURE_OPENAI_API_KEY": "synthetic-provider-credential",
        "APP_PASSWORD": "synthetic-explicit-password",
        "SECRET_ALIAS": "synthetic-provider-credential",
        "NORMAL_ALIAS": "prefix-synthetic-explicit-password",
        "NORMAL": "preserve-me",
    }
    assert safe_command_env(candidate) == {"NORMAL": "preserve-me"}
    assert os.environ["AZURE_OPENAI_API_KEY"] == "synthetic-provider-credential"


def test_local_child_does_not_inherit_credentials(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "synthetic-provider-credential")
    monkeypatch.setenv("ORDINARY_STERION_TEST_VAR", "present")
    env = LocalEnvironment(env={"APP_PASSWORD": "synthetic-explicit-password"})
    code = "import os; print([os.getenv(k) for k in ('AZURE_OPENAI_API_KEY', 'APP_PASSWORD', 'ORDINARY_STERION_TEST_VAR')])"
    import shlex

    result = env.execute({"command": f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"})
    assert result["returncode"] == 0
    assert result["output"].strip() == "[None, None, 'present']"
    assert os.getenv("AZURE_OPENAI_API_KEY") == "synthetic-provider-credential"
    assert env.config.env["APP_PASSWORD"] == "synthetic-explicit-password"


def test_trajectory_and_model_history_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "synthetic-provider-credential")
    register_secrets({"api_key": "synthetic-inline-credential"})
    agent = DefaultAgent(
        model=DeterministicModel(outputs=[]),
        env=LocalEnvironment(env={"APP_PASSWORD": "synthetic-env-password"}),
        system_template="system",
        instance_template="{{ task }}",
    )
    msg = {
        "role": "user",
        "content": "synthetic-provider-credential synthetic-inline-credential synthetic-env-password",
    }
    agent.add_messages(msg)
    assert "synthetic-" not in json.dumps(agent.messages)
    assert "synthetic-" in msg["content"]
    path = tmp_path / "trajectory.json"
    agent.save(path, {"info": {"config": {"model": {"api_key": "synthetic-inline-credential"}}}})
    output = path.read_text()
    assert "synthetic-" not in output
    assert REDACTED in output


def test_file_log_redacts_exception_and_format_args(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-provider-credential")
    path = tmp_path / "sterion.log"
    logger = logging.getLogger("sterion")
    add_file_handler(path, print_path=False)
    handler = logger.handlers[-1]
    try:
        try:
            raise ValueError("synthetic-provider-credential")
        except ValueError:
            logger.exception("Provider error: %s", "synthetic-provider-credential")
    finally:
        logger.removeHandler(handler)
        handler.close()
    log = path.read_text()
    assert "synthetic-provider-credential" not in log
    assert "ValueError" in log and REDACTED in log


def test_setup_masks_existing_key_without_prefilling(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "synthetic-existing-key")
    monkeypatch.setattr(config, "global_config_file", tmp_path / ".env")
    monkeypatch.setattr(config, "_reload_config", lambda: None)
    calls = []
    answers = iter(["azure/test-deployment", "AZURE_OPENAI_API_KEY", ""])

    def fake_prompt(*args, **kwargs):
        calls.append(kwargs)
        return next(answers)

    monkeypatch.setattr(config, "prompt", fake_prompt)
    config.setup()
    assert calls[-1] == {"is_password": True}
    assert "synthetic-existing-key" not in (tmp_path / ".env").read_text()
    assert os.environ["AZURE_OPENAI_API_KEY"] == "synthetic-existing-key"


def test_config_set_masks_sensitive_prompt(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.setattr(config, "global_config_file", path)
    monkeypatch.setattr(config, "_reload_config", lambda: None)
    calls = []

    def fake_prompt(*args, **kwargs):
        calls.append(kwargs)
        return "synthetic-new-key"

    monkeypatch.setattr(config, "prompt", fake_prompt)
    config.set("AZURE_OPENAI_API_KEY", None)
    assert calls == [{"is_password": True}]
    assert "synthetic-new-key" in Path(path).read_text()


@pytest.mark.parametrize("environment", ["docker", "singularity", "bubblewrap"])
def test_container_command_environment_is_filtered(environment, tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    from sterion_agent.environments.docker import DockerEnvironment, DockerEnvironmentConfig
    from sterion_agent.environments.extra.bubblewrap import BubblewrapEnvironment, BubblewrapEnvironmentConfig
    from sterion_agent.environments.singularity import SingularityEnvironment, SingularityEnvironmentConfig

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-provider-credential")
    entries = {"APP_PASSWORD": "synthetic-explicit-password", "APP_MODE": "test"}
    if environment == "docker":
        env = object.__new__(DockerEnvironment)
        env.config = DockerEnvironmentConfig(image="fake", env=entries, forward_env=["OPENAI_API_KEY"])
        env.container_id = "fake"
    elif environment == "singularity":
        env = object.__new__(SingularityEnvironment)
        env.config = SingularityEnvironmentConfig(image="fake", env=entries, forward_env=["OPENAI_API_KEY"])
        env.sandbox_dir = tmp_path / "fake-sandbox"
    else:
        env = object.__new__(BubblewrapEnvironment)
        env.config = BubblewrapEnvironmentConfig(env=entries)
        env.working_dir = tmp_path / "fake-sandbox"
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return CompletedProcess(args, 0, stdout="synthetic-provider-credential")

    monkeypatch.setattr("subprocess.run", run)
    try:
        result = env.execute({"command": "echo test"})
        args, kwargs = calls[0]
        assert not any("synthetic-" in str(arg) for arg in args)
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert "APP_MODE" in " ".join(args)
        assert result["output"] == REDACTED
    finally:
        if environment == "docker":
            env.container_id = None


def test_embedded_assignment_in_error_message_is_redacted():
    content = 'Error details: "provider said password=synthetic-unregistered-password"'
    result = redact(content)
    assert "synthetic-unregistered-password" not in result
    assert result == redact(result)


def test_source_code_credential_references_are_not_rewritten():
    code = 'token = tokens[index]\npassword = os.getenv("APP_PASSWORD")\nmax_tokens=100'
    assert redact(code) == code
