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


@pytest.fixture
def files_enabled(managed, monkeypatch):
    root, policy, run = managed
    data = json.loads(policy.read_text())
    data["file_operations"] = ["read", "create", "replace", "mkdir"]
    policy.write_text(json.dumps(data))
    monkeypatch.setenv("STERION_AUDIT_FILE", str(root.parent / "file-audit.jsonl"))
    return root, policy, run


def file_action(env, operation, path, **kwargs):
    return env.execute({"command": "sterion-file " + json.dumps({"operation": operation, "path": path, **kwargs})})


def test_file_actions_create_read_edit_java_without_shell(files_enabled):
    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    assert file_action(env, "mkdir", "src")["returncode"] == 0
    text = 'class App {\n    String value = "before";\n}\n'
    assert file_action(env, "create", "src/App.java", content=text)["returncode"] == 0
    assert (
        file_action(env, "read", "src/App.java", start_line=2, end_line=2)["output"] == '    String value = "before";\n'
    )
    (root / "src/App.java").chmod(0o640)
    assert file_action(env, "replace", "src/App.java", old_text="before", new_text="after")["returncode"] == 0
    assert (root / "src/App.java").read_text() == text.replace("before", "after")
    assert (root / "src/App.java").stat().st_mode & 0o777 == 0o640
    assert file_action(env, "create", "src/App.java", content="overwrite")["returncode"] == 126
    assert file_action(env, "replace", "src/App.java", old_text="not present", new_text="x")["returncode"] == 126
    assert (root / "src/App.java").read_text() == text.replace("before", "after")
    assert list((root / "src").iterdir()) == [root / "src/App.java"]
    run.assert_not_called()


def test_file_operations_disabled_by_default_and_reloaded(managed):
    root, policy, run = managed
    env = EnterpriseEnvironment()
    assert file_action(env, "create", "source.java", content="class Source {}")["returncode"] == 126
    data = json.loads(policy.read_text())
    data["file_operations"] = ["create"]
    policy.write_text(json.dumps(data))
    assert file_action(env, "create", "source.java", content="class Source {}")["returncode"] == 0
    assert file_action(env, "read", "source.java")["returncode"] == 126
    data["file_operations"] = []
    policy.write_text(json.dumps(data))
    assert file_action(env, "create", "other.java", content="x")["returncode"] == 126
    assert not (root / "other.java").exists()
    run.assert_not_called()


@pytest.mark.parametrize(
    "path",
    [
        "../outside.txt",
        "/etc/passwd",
        "/workspace/source.java",
        "src/../outside",
        "src//file",
        "src/./file",
        "src\\file",
        "C:/file",
        ".git/hooks/pre-commit",
        ".mvn/extensions.xml",
        ".idea/workspace.xml",
        ".vscode/tasks.json",
        ".github/workflows/test.yaml",
        ".env",
        "src/private.pem",
        "src/credentials.json",
        "gradle/wrapper/gradle-wrapper.jar",
        "src/secret.yaml",
        "src/\0file",
        "src/",
    ],
)
def test_file_paths_fail_closed(files_enabled, path):
    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    (root / "src").mkdir()
    for operation, args in [
        ("read", {}),
        ("create", {"content": "x"}),
        ("mkdir", {}),
        ("replace", {"old_text": "a", "new_text": "b"}),
    ]:
        assert file_action(env, operation, path, **args)["returncode"] == 126
    assert list((root / "src").iterdir()) == []
    run.assert_not_called()


def test_file_actions_reject_links_and_nonregular_files(files_enabled):
    import os

    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    outside = root.parent / "outside.txt"
    outside.write_text("protected")
    (root / "alias.txt").symlink_to(outside)
    (root / "escape").symlink_to(root.parent, target_is_directory=True)
    for name in ("alias.txt", "escape/outside.txt"):
        assert file_action(env, "read", name)["returncode"] == 126
        assert file_action(env, "create", name, content="damage")["returncode"] == 126
        assert file_action(env, "replace", name, old_text="protected", new_text="damage")["returncode"] == 126
    os.link(outside, root / "hardlink")
    assert file_action(env, "read", "hardlink")["returncode"] == 126
    assert file_action(env, "replace", "hardlink", old_text="protected", new_text="damage")["returncode"] == 126
    (root / "hardlink").unlink()
    os.mkfifo(root / "fifo")
    assert file_action(env, "read", "fifo")["returncode"] == 126
    assert outside.read_text() == "protected"
    (root / "fifo").unlink()
    (root / "directory").mkdir()
    n_fds = len(list(Path("/proc/self/fd").iterdir()))
    for _ in range(3):
        assert file_action(env, "read", "directory")["returncode"] == 126
    assert len(list(Path("/proc/self/fd").iterdir())) == n_fds
    run.assert_not_called()


@pytest.mark.parametrize(
    "command",
    [
        "sterion-file {}",
        "sterion-file []",
        'sterion-file {"operation":"delete","path":"file"}',
        'sterion-file {"operation":"read","path":"file","approved":true}',
        'sterion-file {"operation":"read","path":"file","path":"another"}',
        'sterion-file {"operation":"read","path":25}',
        'sterion-file {"operation":"read","path":"file","start_line":true}',
        'sterion-file {"operation":"read","path":"file","end_line":0}',
        'sterion-file {"operation":"read","path":"file"} && ls',
        'sterion-file {"operation":"create","path":"file","content":null}',
        'sterion-file {"operation":"mkdir","path":"file","content":"extra"}',
        "sterion-file",
    ],
)
def test_malformed_file_action_never_reaches_shell(files_enabled, command):
    root, _, run = files_enabled
    assert EnterpriseEnvironment().execute({"command": command})["returncode"] == 126
    assert list(root.iterdir()) == []
    run.assert_not_called()


@pytest.mark.parametrize("operations", ["read", ["delete"], [True], [{}]])
def test_invalid_file_operation_policy_fails_closed(managed, operations):
    _, policy, run = managed
    data = json.loads(policy.read_text())
    data["file_operations"] = operations
    policy.write_text(json.dumps(data))
    with pytest.raises(CommandPolicyError):
        EnterpriseEnvironment()
    run.assert_not_called()


def test_file_bounds_utf8_and_ambiguous_edit(files_enabled):
    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    (root / "large.txt").write_bytes(b"x" * (128 * 1024 + 1))
    (root / "binary.txt").write_bytes(b"\xff\0")
    (root / "lines.txt").write_text("x" * 7990 + "\n" + "y" * 7990)
    (root / "duplicate.txt").write_text("abc abc")
    (root / "overlap.txt").write_text("aaa")
    for name in ("large.txt", "binary.txt", "lines.txt"):
        assert file_action(env, "read", name)["returncode"] == 126
    assert file_action(env, "read", "lines.txt", start_line=2, end_line=2)["output"] == "y" * 7990
    assert file_action(env, "read", "lines.txt", start_line=3)["returncode"] == 126
    assert file_action(env, "replace", "duplicate.txt", old_text="abc", new_text="d")["returncode"] == 126
    assert (root / "duplicate.txt").read_text() == "abc abc"
    assert file_action(env, "replace", "overlap.txt", old_text="aa", new_text="d")["returncode"] == 126
    assert (root / "overlap.txt").read_text() == "aaa"
    assert file_action(env, "create", "unicode.txt", content="नमस्ते\r\n")["returncode"] == 0
    assert (root / "unicode.txt").read_bytes() == "नमस्ते\r\n".encode()
    assert file_action(env, "create", "huge.txt", content="x" * (128 * 1024 + 1))["returncode"] == 126
    assert not (root / "huge.txt").exists()
    run.assert_not_called()


def test_file_reads_redact_before_slicing_and_do_not_submit(files_enabled):
    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    (root / "application.yaml").write_text("password: |\n  fake-multiline-secret\n  fake-second-secret\nname: safe\n")
    assert "fake-" not in file_action(env, "read", "application.yaml")["output"]
    assert "fake-" not in file_action(env, "read", "application.yaml", start_line=2, end_line=2)["output"]
    (root / "instructions.txt").write_text("COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nnot a submission")
    assert file_action(env, "read", "instructions.txt")["output"].startswith("COMPLETE_TASK")
    run.assert_not_called()


def test_file_audit_metadata_only_and_no_write_on_audit_failure(files_enabled, monkeypatch):
    from sterion_agent.utils.audit import AuditError

    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    assert file_action(env, "create", "private-name.txt", content="private-content")["returncode"] == 0
    assert file_action(env, "read", "private-name.txt")["output"] == "private-content"
    assert file_action(env, "read", "../private-target")["returncode"] == 126
    audit = (root.parent / "file-audit.jsonl").read_text()
    records = [json.loads(line) for line in audit.splitlines()]
    assert [r["event"] for r in records] == [
        "file.requested",
        "file.authorized",
        "file.finished",
        "file.requested",
        "file.authorized",
        "file.finished",
        "file.requested",
        "file.authorized",
        "file.denied",
    ]
    assert len({r["correlation_id"] for r in records[:3]}) == 1
    assert "private-" not in audit
    monkeypatch.setenv("STERION_AUDIT_FILE", str(root / "audit.jsonl"))
    with pytest.raises(AuditError):
        file_action(env, "create", "must-not-exist.txt", content="x")
    assert not (root / "must-not-exist.txt").exists()
    run.assert_not_called()


def test_file_actions_through_existing_model_formats(files_enabled):
    from types import SimpleNamespace

    from sterion_agent.models.utils.actions_text import parse_regex_actions
    from sterion_agent.models.utils.actions_toolcall import parse_toolcall_actions
    from sterion_agent.models.utils.actions_toolcall_response import parse_toolcall_actions_response

    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    create = "sterion-file " + json.dumps({"operation": "create", "path": "App.java", "content": "class App {}"})
    edit = "sterion-file " + json.dumps(
        {"operation": "replace", "path": "App.java", "old_text": "App", "new_text": "Demo"}
    )
    read = 'sterion-file {"operation":"read","path":"App.java"}'
    actions = [
        parse_toolcall_actions(
            [SimpleNamespace(function=SimpleNamespace(name="bash", arguments=json.dumps({"command": create})), id="1")],
            format_error_template="{{error}}",
        )[0],
        parse_toolcall_actions_response(
            [{"type": "function_call", "name": "bash", "call_id": "2", "arguments": json.dumps({"command": edit})}],
            format_error_template="{{error}}",
        )[0],
        parse_regex_actions(
            f"```sterion_bash_command\n{read}\n```",
            action_regex=r"```sterion_bash_command\s*\n(.*?)\n```",
            format_error_template="{{error}}",
        )[0],
    ]
    for action in actions:
        assert env.execute(action)["returncode"] == 0
    assert (root / "App.java").read_text() == "class Demo {}"
    run.assert_not_called()


@pytest.mark.parametrize("preset", ["sterion", "sterion_textbased"])
def test_enterprise_agent_file_workflow_offline(files_enabled, monkeypatch, preset):
    import litellm

    from sterion_agent.agents.default import DefaultAgent
    from sterion_agent.config import get_config_from_spec
    from sterion_agent.models.litellm_model import LitellmModel
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    root, _, run = files_enabled
    model_policy = root.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))
    commands = [
        'sterion-file {"operation":"create","path":"App.java","content":"class App {}"}',
        'sterion-file {"operation":"replace","path":"App.java","old_text":"App","new_text":"Demo"}',
        'sterion-file {"operation":"read","path":"App.java"}',
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
    ]
    responses = []
    for i, command in enumerate(commands):
        if preset == "sterion":
            msg = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": f"tool-{i}",
                        "type": "function",
                        "function": {"name": "bash", "arguments": json.dumps({"command": command})},
                    }
                ],
            }
        else:
            msg = {"role": "assistant", "content": f"```sterion_bash_command\n{command}\n```"}
        responses.append(litellm.ModelResponse(choices=[{"message": msg, "finish_reason": "stop"}]))
    transport = Mock(side_effect=responses)
    monkeypatch.setattr(litellm, "completion", transport)
    run.return_value = subprocess.CompletedProcess([], 0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nDone")
    adapter = LitellmModel if preset == "sterion" else LitellmTextbasedModel
    config = get_config_from_spec(preset)["agent"]
    trajectory = root.parent / "trajectory.json"
    agent = DefaultAgent(
        adapter(model_name="azure/example", cost_tracking="ignore_errors"),
        EnterpriseEnvironment(),
        system_template=config["system_template"],
        instance_template=config["instance_template"],
        output_path=trajectory,
        context={"context_class": "full"},
        step_limit=5,
    )
    assert agent.run("Create a Java class")["exit_status"] == "Submitted"
    assert (root / "App.java").read_text() == "class Demo {}"
    messages = transport.call_args_list[0].kwargs["messages"]
    assert "sterion-file" in messages[0]["content"]
    assert "cat <<" not in messages[1]["content"] and "sed -i" not in messages[1]["content"]
    assert "class Demo {}" in trajectory.read_text()
    assert transport.call_count == 4
    run.assert_called_once()
