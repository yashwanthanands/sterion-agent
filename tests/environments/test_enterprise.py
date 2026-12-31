"""Offline command-policy and sandbox invocation tests (no namespace runtime required)."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from sterion_agent.agents import get_agent_class
from sterion_agent.environments import enterprise as sandbox
from sterion_agent.environments import get_environment, get_environment_class
from sterion_agent.environments.enterprise import EnterpriseEnvironment
from sterion_agent.environments.local import LocalEnvironment
from sterion_agent.environments.policy import (
    CommandPolicyError,
    command_decision,
    enforce_environment_instance,
    parse_command,
    workspace_cwd,
    workspace_root,
)
from sterion_agent.exceptions import Submitted


@pytest.fixture
def managed(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "allow": ["pwd", "ls -la", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
                "approve": ["python3", "git", "cat"],
            }
        )
    )
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
    monkeypatch.setenv("STERION_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("STERION_COMMAND_POLICY_FILE", str(policy))
    # Namespace support is not required in CI; assert invocation against a mocked runtime only.
    executable = tmp_path / "bwrap"
    executable.touch()
    monkeypatch.setattr(sandbox, "_BWRAP", executable)
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Linux")
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="ok"))
    monkeypatch.setattr(sandbox, "run_sandbox", run)
    return root, policy, run


def test_factory_selects_isolated_environment_and_denies_alternatives(managed):
    env = get_environment({"env": {"PAGER": "cat"}}, default_type="local")
    assert type(env) is EnterpriseEnvironment
    assert get_environment_class("enterprise") is EnterpriseEnvironment
    for spec in ("docker", "bubblewrap", "singularity", "swerex_modal", "unknown.CustomEnvironment"):
        with pytest.raises(CommandPolicyError):
            get_environment_class(spec)
    with pytest.raises(CommandPolicyError):
        LocalEnvironment()
    with pytest.raises(CommandPolicyError):
        get_agent_class("untrusted.CustomAgent")
    with pytest.raises(CommandPolicyError):
        enforce_environment_instance(object())
    managed[2].assert_not_called()


def test_preexisting_unmanaged_environment_is_denied(managed, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "false")
    local = LocalEnvironment()
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
    with pytest.raises(CommandPolicyError):
        local.execute({"command": "pwd"})
    managed[2].assert_not_called()


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "sudo ls",
        "bash -c 'ls'",
        "sh",
        "mkfs.ext4 x",
        "./script",
        "/usr/bin/ls",
        "ls; pwd",
        "ls | cat",
        "ls > file",
        "ls && pwd",
        "$(id)",
        "ls\npwd",
        "ls 'unterminated",
        "",
        "FOO=bar ls",
    ],
)
def test_blocked_or_composite_commands_never_reach_runtime(managed, command):
    result = EnterpriseEnvironment().execute({"command": command})
    assert result["returncode"] == 126 and result["exception_info"]
    managed[2].assert_not_called()


def test_exact_allow_and_literal_argv_no_host_environment(managed, monkeypatch):
    root, _, run = managed
    monkeypatch.setenv("SECRET_TOKEN", "fake-protected-value")
    env = EnterpriseEnvironment(env={"PATH": "/untrusted", "SECRET_TOKEN": "fake-protected-value"})
    assert env.execute({"command": "ls -la"})["output"] == "ok"
    args, kwargs = run.call_args
    argv = args[0]
    assert argv[-3:] == ["--", "/usr/bin/ls", "-la"]
    assert argv[argv.index("--bind") + 1 : argv.index("--bind") + 3] == [str(root), "/workspace"]
    assert {
        "--unshare-all",
        "--unshare-user",
        "--unshare-net",
        "--disable-userns",
        "--clearenv",
        "--die-with-parent",
    } <= set(argv)
    assert kwargs["shell"] is False and kwargs["env"] == {} and kwargs["stdin"] == subprocess.DEVNULL
    assert "fake-protected-value" not in str(run.call_args) and "/untrusted" not in str(run.call_args)
    assert env.execute({"command": "ls -la /"})["returncode"] == 126
    run.assert_called_once()


def test_cwd_containment_and_symlink_escape(managed):
    root, _, run = managed
    (root / "sub").mkdir()
    assert workspace_cwd(root, "sub") == "/workspace/sub"
    (root / "escape").symlink_to(root.parent, target_is_directory=True)
    env = EnterpriseEnvironment()
    for cwd in ("..", "escape", str(root.parent), "missing"):
        assert env.execute({"command": "pwd"}, cwd=cwd)["returncode"] == 126
    run.assert_not_called()
    assert env.execute({"command": "pwd"}, cwd="sub")["returncode"] == 0
    argv = run.call_args.args[0]
    assert argv[argv.index("--chdir") + 1] == "/workspace/sub"


def test_approval_is_per_invocation_and_denied_unattended(managed, monkeypatch):
    _, _, run = managed
    env = EnterpriseEnvironment()
    # No terminal in CI; even a model-supplied approval field is ignored.
    monkeypatch.setattr(sandbox, "request_approval", Mock(side_effect=[False, True, False]))
    action = {"command": "python3 -c 'print(1)'", "approved": True}
    assert env.execute(action)["returncode"] == 126
    run.assert_not_called()
    assert env.execute(action)["returncode"] == 0
    assert run.call_args.args[0][-3:] == ["/usr/bin/python3", "-c", "print(1)"]
    assert env.execute(action)["returncode"] == 126
    run.assert_called_once()


def test_actual_approval_requires_tty_and_exact_word(monkeypatch):
    from sterion_agent.environments import policy

    stdin = Mock()
    stderr = Mock()
    monkeypatch.setattr(policy.sys, "stdin", stdin)
    monkeypatch.setattr(policy.sys, "stderr", stderr)
    stdin.isatty.return_value = False
    prompt = Mock(side_effect=["", "/y", "APPROVE"])
    monkeypatch.setattr("builtins.input", prompt)
    assert not policy.request_approval(("git", "status"), "/workspace")
    prompt.assert_not_called()
    stdin.isatty.return_value = stderr.isatty.return_value = True
    assert not policy.request_approval(("git", "status"), "/workspace")
    assert not policy.request_approval(("git", "status"), "/workspace")
    assert policy.request_approval(("git", "status"), "/workspace")


def test_policy_revoked_during_approval(managed, monkeypatch):
    _, policy, run = managed
    env = EnterpriseEnvironment()

    def revoke(*args):
        policy.write_text('{"allow": [], "approve": []}')
        return True

    monkeypatch.setattr(sandbox, "request_approval", revoke)
    assert env.execute({"command": "git status"})["returncode"] == 126
    run.assert_not_called()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{}",
        '{"allow": [], "allow": [], "approve": []}',
        '{"allow": ["rm -rf /"], "approve": []}',
        '{"allow": [], "approve": ["bash"]}',
        '{"allow": [], "approve": "git"}',
    ],
)
def test_malformed_policy_fails_closed(managed, content):
    _, policy, run = managed
    policy.write_text(content)
    with pytest.raises(CommandPolicyError):
        EnterpriseEnvironment()
    run.assert_not_called()


def test_missing_policy_and_workspace_validation(managed, monkeypatch):
    root, policy, run = managed
    monkeypatch.setenv("STERION_WORKSPACE_ROOT", str(root.parent))
    with pytest.raises(CommandPolicyError):
        workspace_root()
    monkeypatch.setenv("STERION_WORKSPACE_ROOT", str(root))
    policy.unlink()
    with pytest.raises(CommandPolicyError):
        EnterpriseEnvironment()
    monkeypatch.delenv("STERION_COMMAND_POLICY_FILE")
    with pytest.raises(CommandPolicyError):
        workspace_root()
    run.assert_not_called()


def test_runtime_unavailable_or_fails_no_fallback(managed, monkeypatch):
    _, _, run = managed
    env = EnterpriseEnvironment()
    run.side_effect = OSError("runtime unavailable")
    assert env.execute({"command": "pwd"})["returncode"] == 126
    run.assert_called_once()
    monkeypatch.setattr(sandbox, "_BWRAP", Path("/nonexistent/bwrap"))
    with pytest.raises(CommandPolicyError, match="no host fallback"):
        EnterpriseEnvironment()
    run.assert_called_once()


def test_policy_decision_and_completion(managed):
    _, _, run = managed
    assert command_decision(parse_command("ls -la")) == "allow"
    assert command_decision(parse_command("git status")) == "approve"
    run.return_value = subprocess.CompletedProcess([], 0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nDone")
    with pytest.raises(Submitted):
        EnterpriseEnvironment().execute({"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"})


def test_regular_mode_remains_local(managed, monkeypatch):
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "false")
    assert type(get_environment({}, default_type="local")) is LocalEnvironment
    managed[2].assert_not_called()


def test_workspace_hardlinks_and_special_files_denied(managed):
    import os

    root, _, run = managed
    env = EnterpriseEnvironment()
    outside = root.parent / "outside.txt"
    outside.write_text("protected")
    hardlink = root / "link"
    os.link(outside, hardlink)
    assert env.execute({"command": "pwd"})["returncode"] == 126
    hardlink.unlink()
    fifo = root / "pipe"
    os.mkfifo(fifo)
    assert env.execute({"command": "pwd"})["returncode"] == 126
    run.assert_not_called()
    assert outside.read_text() == "protected"


def test_unattended_agent_modes_cannot_bypass_enterprise_approval(managed, monkeypatch):
    from sterion_agent.agents.interactive import InteractiveAgent
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    root, _, run = managed
    model_policy = root.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))
    approval = Mock(return_value=False)
    monkeypatch.setattr(sandbox, "request_approval", approval)
    agent = InteractiveAgent(
        LitellmTextbasedModel(model_name="azure/example"),
        EnterpriseEnvironment(),
        system_template="test",
        instance_template="{{task}}",
        mode="yolo",
        whitelist_actions=[".*"],
    )
    message = {"role": "assistant", "content": "", "extra": {"actions": [{"command": "git status"}]}}
    for mode in ("yolo", "confirm", "human"):
        agent.config.mode = mode
        assert "approval" in str(agent.execute_actions(message))
    assert approval.call_count == 3
    run.assert_not_called()


def test_command_audit_lifecycle_and_payload_exclusion(managed, monkeypatch):
    root, _, run = managed
    audit_path = root.parent / "audit.jsonl"
    monkeypatch.setenv("STERION_AUDIT_FILE", str(audit_path))
    monkeypatch.setattr(sandbox, "request_approval", Mock(return_value=True))
    env = EnterpriseEnvironment()
    run.return_value = subprocess.CompletedProcess([], 0, stdout="private-output")
    assert env.execute({"command": "python3 -c 'private-argument'"})["returncode"] == 0
    assert env.execute({"command": "rm -rf private-target"})["returncode"] == 126
    data = [json.loads(line) for line in audit_path.read_text().splitlines()]
    assert [r["event"] for r in data] == [
        "command.requested",
        "command.approval_requested",
        "command.approval_decided",
        "command.authorized",
        "command.finished",
        "command.requested",
        "command.denied",
    ]
    assert len({r["correlation_id"] for r in data[:5]}) == 1
    assert "private-" not in audit_path.read_text()
