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
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Sterion Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "baseline",
        ],
        check=True,
    )
    monkeypatch.setenv("STERION_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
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
    assert argv[argv.index("--bind") + 1 : argv.index("--bind") + 3] == [str(env.root), "/workspace"]
    assert env.root != root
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
    env = EnterpriseEnvironment()
    root = env.root
    (root / "sub").mkdir()
    assert workspace_cwd(root, "sub") == "/workspace/sub"
    (root / "escape").symlink_to(root.parent, target_is_directory=True)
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
    root = env.root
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
    data = [
        r for line in audit_path.read_text().splitlines() if (r := json.loads(line))["event"].startswith("command.")
    ]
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
    root = env.root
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
    root = env.root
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
    root = env.root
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
    root = env.root
    (root / "alias.txt").symlink_to(outside)
    (root / "escape").symlink_to(outside.parent, target_is_directory=True)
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
    env = EnterpriseEnvironment()
    assert env.execute({"command": command})["returncode"] == 126
    assert list(env.root.iterdir()) == []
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
    root = env.root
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
    root = env.root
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
    records = [r for line in audit.splitlines() if (r := json.loads(line))["event"].startswith("file.")]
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
    assert not (env.root / "must-not-exist.txt").exists()
    run.assert_not_called()


def test_file_actions_through_existing_model_formats(files_enabled):
    from types import SimpleNamespace

    from sterion_agent.models.utils.actions_text import parse_regex_actions
    from sterion_agent.models.utils.actions_toolcall import parse_toolcall_actions
    from sterion_agent.models.utils.actions_toolcall_response import parse_toolcall_actions_response

    root, _, run = files_enabled
    env = EnterpriseEnvironment()
    root = env.root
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
    result = agent.run("Create a Java class")
    assert result["exit_status"] == "Submitted"
    assert not (root / "App.java").exists()
    assert not agent.env.root.exists()
    patch = Path(result["workspace_patch"])
    assert "+class Demo {}" in patch.read_text()
    subprocess.run(["git", "-C", str(root), "apply", "--check", "-p2", str(patch)], check=True)
    messages = transport.call_args_list[0].kwargs["messages"]
    assert "sterion-file" in messages[0]["content"]
    assert "cat <<" not in messages[1]["content"] and "sed -i" not in messages[1]["content"]
    assert "class Demo {}" in trajectory.read_text()
    assert transport.call_count == 4
    run.assert_called_once()


def _commit_source(root: Path):
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Sterion Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "source",
        ],
        check=True,
    )


def test_disposable_snapshot_ignores_dirty_index_untracked_and_git_metadata(files_enabled):
    source, _, run = files_enabled
    (source / "App.java").write_text("class Original {}\n")
    (source / "Delete.java").write_text("class Delete {}\n")
    _commit_source(source)
    (source / "App.java").write_text("class Staged {}\n")
    subprocess.run(["git", "-C", str(source), "add", "App.java"], check=True)
    (source / "App.java").write_text("class Dirty {}\n")
    (source / "untracked.txt").write_text("not copied")
    hook = source / ".git/hooks/pre-commit"
    hook.write_text("must not run")
    before = subprocess.check_output(["git", "-C", str(source), "status", "--porcelain"])
    with EnterpriseEnvironment() as first, EnterpriseEnvironment() as second:
        assert first.root != second.root != source
        assert (first.root / "App.java").read_text() == "class Original {}\n"
        assert not (first.root / ".git").exists() and not (first.root / "untracked.txt").exists()
        assert file_action(first, "replace", "App.java", old_text="Original", new_text="Reviewed")["returncode"] == 0
        assert file_action(first, "create", "New.java", content="class New {}\n")["returncode"] == 0
        (first.root / "Delete.java").unlink()
        assert (second.root / "App.java").read_text() == "class Original {}\n"
        patch = first.workspace.export_patch()
        assert patch.is_file() and patch.stat().st_mode & 0o777 == 0o600
        assert (patch.parent / "base-commit.txt").read_text().strip() == first.workspace.commit
        assert (
            "Reviewed" in patch.read_text() and "New.java" in patch.read_text() and "Delete.java" in patch.read_text()
        )
        # Validate the complete patch against a separate clean checkout, never the original.
        clean = source.parent / "clean"
        subprocess.run(["git", "clone", "-q", "--no-local", str(source), str(clean)], check=True)
        subprocess.run(["git", "-C", str(clean), "apply", "--check", "-p2", str(patch)], check=True)
        subprocess.run(["git", "-C", str(clean), "apply", "-p2", str(patch)], check=True)
        assert (clean / "App.java").read_text() == "class Reviewed {}\n"
        assert (clean / "New.java").exists() and not (clean / "Delete.java").exists()
    assert not first.root.exists() and not second.root.exists()
    assert first.execute({"command": "pwd"})["returncode"] == 126
    assert file_action(first, "create", "after.java", content="x")["returncode"] == 126
    assert (source / "App.java").read_text() == "class Dirty {}\n"
    assert (source / "Delete.java").exists() and not (source / "New.java").exists()
    assert hook.read_text() == "must not run"
    assert subprocess.check_output(["git", "-C", str(source), "status", "--porcelain"]) == before
    run.assert_not_called()


@pytest.mark.parametrize(
    "path",
    [
        ".git/hooks/pre-commit",
        ".mvn/extensions.xml",
        ".vscode/tasks.json",
        ".github/workflows/poison.yml",
        "gradle/wrapper/gradle-wrapper.jar",
        "secret.pem",
        ".env",
    ],
)
def test_poisoned_workspace_cannot_export_patch(files_enabled, path):
    source, _, _ = files_enabled
    with EnterpriseEnvironment() as env:
        target = env.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("untrusted")
        with pytest.raises(CommandPolicyError, match="could not be safely exported"):
            env.workspace.export_patch()
        assert env.workspace.patch is None
        assert not (source / path).exists()


def test_workspace_discard_no_changes_and_links(files_enabled):
    source, _, _ = files_enabled
    with EnterpriseEnvironment() as env:
        assert env.workspace.export_patch() is None
        (env.root / "link").symlink_to(source)
        with pytest.raises(CommandPolicyError):
            env.workspace.export_patch()
    assert not env.root.exists()
    assert (source / ".git").is_dir()


def test_snapshot_rejects_committed_symlink_and_non_git_source(managed, monkeypatch):
    source, _, _ = managed
    (source / "link").symlink_to(source.parent)
    _commit_source(source)
    with pytest.raises(CommandPolicyError, match="symlinks"):
        EnterpriseEnvironment()
    non_git = source.parent / "non-git"
    non_git.mkdir()
    monkeypatch.setenv("STERION_WORKSPACE_ROOT", str(non_git))
    with pytest.raises(CommandPolicyError):
        EnterpriseEnvironment()


def test_snapshot_cleanup_on_exception(files_enabled):
    source, _, _ = files_enabled
    with pytest.raises(RuntimeError):  # noqa: PT012
        with EnterpriseEnvironment() as env:
            assert file_action(env, "create", "Unfinished.java", content="class Unfinished {}")["returncode"] == 0
            raise RuntimeError("abort")
    assert not env.root.exists()
    assert not (source / "Unfinished.java").exists()
    assert env.workspace.patch is None


def test_workspace_cannot_export_binary_or_new_executable(files_enabled):
    _, _, _ = files_enabled
    with EnterpriseEnvironment() as env:
        path = env.root / "binary.dat"
        path.write_bytes(b"\0binary")
        with pytest.raises(CommandPolicyError):
            env.workspace.export_patch()
        path.unlink()
        path = env.root / "run.sh"
        path.write_text("echo harmless")
        path.chmod(0o755)
        with pytest.raises(CommandPolicyError):
            env.workspace.export_patch()


@pytest.mark.parametrize("scenario", ["limit", "protected", "trajectory"])
def test_enterprise_agent_discards_incomplete_or_denied_review(files_enabled, monkeypatch, scenario):
    import litellm

    from sterion_agent.agents.default import DefaultAgent
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    source, _, run = files_enabled
    model_policy = source.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))
    env = EnterpriseEnvironment()
    command = 'sterion-file {"operation":"create","path":"New.java","content":"class New {}"}'
    if scenario == "protected":
        (env.root / ".git").mkdir()
        (env.root / ".git/config").write_text("untrusted")
        command = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
        run.return_value = subprocess.CompletedProcess([], 0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nDone")
    response = litellm.ModelResponse(choices=[{"message": {"content": f"```sterion_bash_command\n{command}\n```"}}])
    transport = Mock(return_value=response)
    monkeypatch.setattr(litellm, "completion", transport)
    trajectory = (source if scenario == "trajectory" else source.parent) / "run.json"
    agent = DefaultAgent(
        LitellmTextbasedModel(model_name="azure/example", cost_tracking="ignore_errors"),
        env,
        system_template="test",
        instance_template="{{task}}",
        context={"context_class": "full"},
        output_path=trajectory,
        step_limit=1,
    )
    if scenario == "trajectory":
        with pytest.raises(ValueError, match="trajectory must be outside"):
            agent.run("task")
        transport.assert_not_called()
        assert not trajectory.exists()
    elif scenario == "protected":
        with pytest.raises(CommandPolicyError, match="could not be safely exported"):
            agent.run("task")
        assert json.loads(trajectory.read_text())["info"]["exit_status"] == "WorkspaceReviewDenied"
    else:
        assert agent.run("task")["exit_status"] == "LimitsExceeded"
    assert env.workspace.patch is None and not env.root.exists()
    assert not (source / "New.java").exists()


def test_snapshot_ignores_inherited_git_settings(managed, monkeypatch):
    source, _, _ = managed
    (source / "App.java").write_text("class App {}")
    _commit_source(source)
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    monkeypatch.setenv("GIT_WORK_TREE", "/nonexistent")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/nonexistent")
    with EnterpriseEnvironment() as env:
        assert (env.root / "App.java").read_text() == "class App {}"
        assert env.workspace.export_patch() is None


def test_snapshot_uses_real_head_not_local_replacement_ref(managed):
    source, _, _ = managed
    (source / "App.java").write_text("class Original {}")
    _commit_source(source)
    original = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    (source / "App.java").write_text("class Replaced {}")
    _commit_source(source)
    replacement = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(source), "checkout", "-q", "--detach", original], check=True)
    subprocess.run(["git", "-C", str(source), "replace", original, replacement], check=True)
    with EnterpriseEnvironment() as env:
        assert env.workspace.commit == original
        assert (env.root / "App.java").read_text() == "class Original {}"


@pytest.fixture
def java_managed(files_enabled, monkeypatch):
    from sterion_agent.environments import build

    source, policy, run = files_enabled
    (source / "pom.xml").write_text("<project><groupId>org.springframework.boot</groupId></project>")
    (source / "build.gradle").write_text("plugins { id 'java' }")
    (source / "App.java").write_text("class Original {}")
    _commit_source(source)
    runtime = source.parent / "runtime"
    jdk = runtime / "jvm/jdk21"
    (jdk / "bin").mkdir(parents=True)
    (jdk / "release").write_text('JAVA_VERSION="21.0.1"\n')
    tools = runtime / "bin"
    tools.mkdir()
    for executable in (jdk / "bin/java", jdk / "bin/javac", tools / "mvn", tools / "gradle"):
        executable.write_text("synthetic executable (not run)")
        executable.chmod(0o755)
    monkeypatch.setattr(build, "JDK_ROOT", jdk.parent)
    monkeypatch.setattr(build, "TOOL_ROOT", tools)
    maven = source.parent / "seed/repository"
    gradle = source.parent / "seed/modules-2"
    for seed in (maven, gradle):
        seed.mkdir(parents=True)
        (seed / "dependency.jar").write_bytes(b"synthetic cache")
    data = json.loads(policy.read_text())
    data["allow"] += [
        "sterion-build detect",
        *(f"sterion-build {tool} {goal}" for tool in ("maven", "gradle") for goal in ("compile", "test", "verify")),
    ]
    data["java_build"] = {
        "java_home": str(jdk),
        "maven_repository": str(maven),
        "gradle_modules": str(gradle),
        "timeout_seconds": 120,
    }
    policy.write_text(json.dumps(data))
    return source, policy, run, maven, gradle


@pytest.mark.parametrize(
    ("tool", "goal", "actual"),
    [
        ("maven", "compile", "compile"),
        ("maven", "test", "test"),
        ("maven", "verify", "verify"),
        ("gradle", "compile", "classes"),
        ("gradle", "test", "test"),
        ("gradle", "verify", "check"),
    ],
)
def test_managed_java_build_is_offline_and_disposable(java_managed, monkeypatch, tool, goal, actual):
    source, _, run, maven, gradle = java_managed
    monkeypatch.setenv("MAVEN_OPTS", "untrusted")
    monkeypatch.setenv("JAVA_HOME", "/host/jdk")
    monkeypatch.setenv("GRADLE_USER_HOME", "/host/gradle")
    with EnterpriseEnvironment() as env:
        (env.root / "App.java").write_text("class Draft {}")
        seen = []

        def sandbox_build(argv, **kwargs):
            work = Path(argv[argv.index("/workspace") - 1])
            cache = Path(argv[argv.index("/sterion-build-cache") - 1])
            cfg = Path(argv[argv.index("/sterion-build-config") - 1])
            seen.extend((work, cache, cfg))
            assert work != env.root and work != source
            assert (work / "App.java").read_text() == "class Draft {}"
            assert not (work / ".git").exists()
            assert argv[argv.index("/sterion-build-cache") - 2] == "--bind"
            assert argv[argv.index("/sterion-build-config") - 2] == "--ro-bind"
            assert "--unshare-net" in argv and "--clearenv" in argv
            assert kwargs["env"] == {} and kwargs["shell"] is False and kwargs["timeout"] == 120
            assert argv[-1] == actual and "--offline" in argv
            assert "untrusted" not in str(argv) and "/host/jdk" not in str(argv)
            assert not any(str(seed) in argv for seed in (maven, gradle))
            if tool == "maven":
                assert "--global-settings" in argv and "--batch-mode" in argv
                assert "<offline>true</offline>" in (cfg / "settings.xml").read_text()
                dep = cache / "repository/dependency.jar"
            else:
                assert "--no-daemon" in argv and "--gradle-user-home" in argv
                dep = cache / "gradle/caches/modules-2/dependency.jar"
            assert dep.read_bytes() == b"synthetic cache"
            dep.write_bytes(b"build-modified cache")
            (work / "App.java").write_text("class Poisoned {}")
            (work / "generated.class").write_bytes(b"\0binary")
            return subprocess.CompletedProcess(argv, 0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nBUILD SUCCESS")

        run.side_effect = sandbox_build
        result = env.execute({"command": f"sterion-build {tool} {goal}"})
        assert result["returncode"] == 0 and "BUILD SUCCESS" in result["output"]
        assert all(not p.exists() for p in seen)
        assert (env.root / "App.java").read_text() == "class Draft {}"
        assert not (env.root / "generated.class").exists()
        assert (source / "App.java").read_text() == "class Original {}"
        assert (maven / "dependency.jar").read_bytes() == (gradle / "dependency.jar").read_bytes() == b"synthetic cache"
        patch = env.workspace.export_patch().read_text()
        assert "class Draft" in patch and "Poisoned" not in patch and "generated.class" not in patch
        run.assert_called_once()


@pytest.mark.parametrize(
    "command",
    [
        "mvn test",
        "gradle test",
        "sterion-build maven deploy",
        "sterion-build gradle publish",
        "sterion-build maven test -DskipTests",
        "sterion-build gradle test --online",
        "sterion-build maven test ../outside",
        "sterion-build maven test /etc",
        "sterion-build gradle test .git",
        "sterion-build maven test && pwd",
    ],
)
def test_build_flags_and_direct_launch_denied(java_managed, command):
    _, _, run, _, _ = java_managed
    with EnterpriseEnvironment() as env:
        assert env.execute({"command": command})["returncode"] == 126
    run.assert_not_called()


def test_detect_and_failure_observation(java_managed, monkeypatch):
    source, _, run, _, _ = java_managed
    monkeypatch.setenv("DB_PASS", "synthetic-build-secret")
    with EnterpriseEnvironment() as env:
        result = env.execute({"command": "sterion-build detect"})
        assert result["returncode"] == 0 and "gradle, maven" in result["output"] and "marker: yes" in result["output"]
        run.return_value = subprocess.CompletedProcess(
            [], 1, stdout="Compilation failure\nDB_PASS=synthetic-build-secret"
        )
        result = env.execute({"command": "sterion-build maven test"})
        assert result["returncode"] == 1
        assert "Compilation failure" in result["output"] and "synthetic-build-secret" not in result["output"]
        assert "Offline build failed" in result["exception_info"]
        assert "synthetic-build-secret" not in (source.parent / "file-audit.jsonl").read_text()
        run.assert_called_once()


@pytest.mark.parametrize(
    "problem",
    [
        "missing_policy",
        "bad_jdk",
        "missing_compiler",
        "linked_cache",
        "maven_config",
        "missing_descriptor",
        "missing_tool",
        "source_cache",
    ],
)
def test_build_runtime_configuration_fails_closed(java_managed, problem):
    source, policy, run, maven, _ = java_managed
    data = json.loads(policy.read_text())
    jdk = Path(data["java_build"]["java_home"])
    if problem == "missing_policy":
        data.pop("java_build")
    elif problem == "bad_jdk":
        (jdk / "release").write_text('JAVA_VERSION="17.0.1"')
    elif problem == "missing_compiler":
        (jdk / "bin/javac").unlink()
    elif problem == "linked_cache":
        (maven / "outside").symlink_to(source / "App.java")
    elif problem == "missing_tool":
        (jdk.parent.parent / "bin/mvn").unlink()
    elif problem == "source_cache":
        data["java_build"]["maven_repository"] = str(source / "repository")
        (source / "repository").mkdir()
    policy.write_text(json.dumps(data))
    with EnterpriseEnvironment() as env:
        if problem == "maven_config":
            (env.root / ".mvn").mkdir()
            (env.root / ".mvn/maven.config").write_text("-DskipTests")
        elif problem == "missing_descriptor":
            (env.root / "pom.xml").unlink()
        assert env.execute({"command": "sterion-build maven test"})["returncode"] == 126
    run.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        {},
        {"java_home": "relative", "maven_repository": "/cache/repository"},
        {"java_home": "/jdk", "maven_repository": "/cache/repository", "timeout_seconds": True},
        {"java_home": "/jdk", "gradle_modules": "/cache/modules-2", "timeout_seconds": 901},
    ],
)
def test_malformed_build_policy_denies_environment(managed, invalid):
    _, policy, run = managed
    data = json.loads(policy.read_text())
    data["java_build"] = invalid
    policy.write_text(json.dumps(data))
    with pytest.raises(CommandPolicyError, match="Java build policy"):
        EnterpriseEnvironment()
    run.assert_not_called()


def test_build_approval_and_timeout(java_managed, monkeypatch):
    _, policy, run, _, _ = java_managed
    data = json.loads(policy.read_text())
    data["allow"].remove("sterion-build maven test")
    data["approve"].append("sterion-build")
    policy.write_text(json.dumps(data))
    with EnterpriseEnvironment() as env:
        approval = Mock(side_effect=[False, True])
        monkeypatch.setattr(sandbox, "request_approval", approval)
        assert env.execute({"command": "sterion-build maven test", "approved": True})["returncode"] == 126
        run.assert_not_called()
        run.side_effect = subprocess.TimeoutExpired("fake", 5)
        result = env.execute({"command": "sterion-build maven test"}, timeout=5)
        assert result["returncode"] == 126 and "timed out" in result["exception_info"]
        assert run.call_args.kwargs["timeout"] == 5
        assert not list(env.workspace.directory.glob("build-*"))


def test_java_agent_corrects_build_failure_and_exports_only_draft(java_managed, monkeypatch):
    import litellm

    from sterion_agent.agents.default import DefaultAgent
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    source, _, run, _, _ = java_managed
    model_policy = source.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))
    commands = [
        'sterion-file {"operation":"replace","path":"App.java","old_text":"Original","new_text":"Broken"}',
        "sterion-build maven test",
        'sterion-file {"operation":"replace","path":"App.java","old_text":"Broken","new_text":"Fixed"}',
        "sterion-build maven test",
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
    ]
    responses = [
        litellm.ModelResponse(choices=[{"message": {"content": f"```sterion_bash_command\n{command}\n```"}}])
        for command in commands
    ]
    transport = Mock(side_effect=responses)
    monkeypatch.setattr(litellm, "completion", transport)

    def build_result(argv, **kwargs):
        if argv[-1] == "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT":
            return subprocess.CompletedProcess(argv, 0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nDone")
        tree = Path(argv[argv.index("/workspace") - 1])
        content = (tree / "App.java").read_text()
        (tree / "out.class").write_bytes(b"\0artifact")
        return subprocess.CompletedProcess(
            argv, 1 if "Broken" in content else 0, stdout="Compilation error" if "Broken" in content else "Tests passed"
        )

    run.side_effect = build_result
    env = EnterpriseEnvironment()
    trajectory = source.parent / "java-run.json"
    agent = DefaultAgent(
        LitellmTextbasedModel(model_name="azure/example", cost_tracking="ignore_errors"),
        env,
        system_template="test",
        instance_template="{{task}}",
        context={"context_class": "full"},
        output_path=trajectory,
        step_limit=6,
    )
    result = agent.run("Fix the Java class")
    assert result["exit_status"] == "Submitted"
    patch = Path(result["workspace_patch"]).read_text()
    assert "class Fixed" in patch and "class Broken" not in patch and "out.class" not in patch
    assert (source / "App.java").read_text() == "class Original {}"
    assert not env.root.exists()
    assert "Compilation error" in trajectory.read_text() and "Tests passed" in trajectory.read_text()
    assert "Compilation error" in str(transport.call_args_list[2].kwargs["messages"])
    assert run.call_count == 3 and transport.call_count == 5


def test_build_module_path_and_revoked_policy(java_managed, monkeypatch):
    _, policy, run, _, _ = java_managed
    data = json.loads(policy.read_text())
    data["allow"].append("sterion-build detect services/orders")
    data["approve"].append("sterion-build")
    policy.write_text(json.dumps(data))
    with EnterpriseEnvironment() as env:
        project = env.root / "services/orders"
        project.mkdir(parents=True)
        (project / "pom.xml").write_text("<project/>")
        assert "maven" in env.execute({"command": "sterion-build detect services/orders"})["output"]

        def revoke(*args):
            data["approve"].remove("sterion-build")
            policy.write_text(json.dumps(data))
            return True

        monkeypatch.setattr(sandbox, "request_approval", revoke)
        assert env.execute({"command": "sterion-build maven test services/orders"})["returncode"] == 126
        run.assert_not_called()
        data["allow"].append("sterion-build maven test services/orders")
        policy.write_text(json.dumps(data))
        assert env.execute({"command": "sterion-build maven test services/orders"})["returncode"] == 0
        argv = run.call_args.args[0]
        assert argv[argv.index("--chdir") + 1] == "/workspace/services/orders"


@pytest.mark.parametrize("approve", [True, False])
def test_planned_java_workflow_offline(java_managed, monkeypatch, approve):
    import litellm

    from sterion_agent.agents.workflow import WorkflowAgent
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    source, _, run, _, _ = java_managed
    model_policy = source.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))

    def edit(old, new):
        return "sterion-file " + json.dumps(
            {"operation": "replace", "path": "App.java", "old_text": old, "new_text": new}
        )

    propose = "sterion-plan " + json.dumps(
        {
            "summary": "Fix Java class",
            "steps": ["Edit class", "Run verification"],
            "paths": ["App.java"],
            "verification": ["sterion-build maven verify"],
            "acceptance_criteria": ["Java verification succeeds"],
        }
    )
    commands = [
        edit("Original", "Unapproved"),
        "sterion-build maven verify",
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        "sterion-build detect",
        'sterion-inspect {"view":"modules"}',
        propose,
        'sterion-file {"operation":"create","path":"Other.java","content":"class Other {}"}',
        edit("Original", "Broken"),
        "sterion-build maven verify",
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        edit("Broken", "Fixed"),
        "sterion-build maven verify",
        edit("Fixed", "Final"),
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        "sterion-build maven verify",
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",  # Quality review is still missing.
        'sterion-review {"criteria":[{"index":1,"status":"uncertain","evidence":"Need more evidence","paths":["App.java"]}],"findings":[]}',
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",  # Uncertain criteria block submission.
        'sterion-review {"criteria":[{"index":1,"status":"met","evidence":"Synthetic verification passed","paths":["App.java"]}],"findings":[]}',
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
    ]
    responses = [
        litellm.ModelResponse(choices=[{"message": {"content": f"```sterion_bash_command\n{command}\n```"}}])
        for command in commands
    ]
    transport = Mock(side_effect=responses)
    monkeypatch.setattr(litellm, "completion", transport)
    # Simulate the human decision and unavailable sandbox only; the actual workflow and file operations run.
    monkeypatch.setattr("sterion_agent.agents.workflow.request_plan_approval", lambda plan: approve)

    def build_result(argv, **kwargs):
        if argv[-1] == "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT":
            return subprocess.CompletedProcess(argv, 0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nDone")
        tree = Path(argv[argv.index("/workspace") - 1])
        content = (tree / "App.java").read_text()
        assert "Unapproved" not in content and not (tree / "Other.java").exists()
        (tree / "out.class").write_bytes(b"\0artifact")
        return subprocess.CompletedProcess(argv, int("Broken" in content), stdout="Synthetic build result")

    run.side_effect = build_result
    env = EnterpriseEnvironment()
    trajectory = source.parent / "planned-run.json"
    agent = WorkflowAgent(
        LitellmTextbasedModel(model_name="azure/example", cost_tracking="ignore_errors"),
        env,
        system_template="test",
        instance_template="{{task}}",
        mode="yolo",
        context={"context_class": "full"},
        output_path=trajectory,
        step_limit=25,
    )
    result = agent.run("Fix Java class")
    assert (source / "App.java").read_text() == "class Original {}"
    assert not env.root.exists() and not (source / "Other.java").exists()
    data = json.loads(trajectory.read_text())
    assert "committed_baseline" in trajectory.read_text()
    if approve:
        assert result["exit_status"] == "Submitted"
        patch = Path(result["workspace_patch"]).read_text()
        assert "class Final" in patch and "out.class" not in patch and "Other.java" not in patch
        report_path = Path(result["workspace_patch"]).with_name("quality-review.json")
        report = json.loads(report_path.read_text())
        assert report == data["info"]["workflow"]["quality_review"]
        assert report["status"] == "passed" and report["unmet_or_uncertain_criteria"] == 0
        assert report_path.stat().st_mode & 0o777 == 0o600
        assert "passing quality review" in trajectory.read_text()
        assert "uncertain" in trajectory.read_text()
        assert run.call_count == 4 and transport.call_count == len(commands)
        assert data["info"]["workflow"]["status"] == "review_requested"
        assert data["info"]["workflow"]["verified_commands"] == 1
        assert "must pass on the final draft" in trajectory.read_text()
        assert "outside the approved plan" in trajectory.read_text()
    else:
        assert result["exit_status"] == "WorkflowApprovalDenied" and "workspace_patch" not in result
        assert run.call_count == 0 and transport.call_count == 6
        assert data["info"]["workflow"]["plan"] is None


def test_workflow_inspection_requires_current_read_policy(java_managed, monkeypatch):
    from sterion_agent.agents.workflow import WorkflowAgent
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    source, policy, run, _, _ = java_managed
    model_policy = source.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))
    with EnterpriseEnvironment() as env:
        agent = WorkflowAgent(
            LitellmTextbasedModel(model_name="azure/example", cost_tracking="ignore_errors"),
            env,
            system_template="test",
            instance_template="{{task}}",
        )
        action = {"command": 'sterion-inspect {"view":"paths"}'}
        result = agent._execute_workflow_action(action)
        assert result["returncode"] == 0 and "App.java" in result["output"]
        assert agent._repository_index is not None
        data = json.loads(policy.read_text())
        data["file_operations"].remove("read")
        policy.write_text(json.dumps(data))
        with pytest.raises(CommandPolicyError, match="File operation is not approved"):
            agent._execute_workflow_action(action)
        assert "App.java" not in agent._additional_system_instructions()
        assert (env.root / "App.java").read_text() == "class Original {}"
        run.assert_not_called()


@pytest.mark.parametrize("accept_replan", [True, False])
def test_clarification_and_replan_offline(java_managed, monkeypatch, accept_replan):
    import io

    import litellm

    from sterion_agent.agents.workflow import WorkflowAgent
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    source, _, run, _, _ = java_managed
    model_policy = source.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))

    def proposal(paths, criteria):
        return "sterion-plan " + json.dumps(
            {
                "summary": "Update Java implementation",
                "steps": ["Edit Java", "Verify"],
                "paths": paths,
                "verification": ["sterion-build maven verify"],
                "acceptance_criteria": criteria,
            }
        )

    edit = 'sterion-file {"operation":"replace","path":"App.java","old_text":"Original","new_text":"Fixed"}'
    add_test = 'sterion-file {"operation":"create","path":"AppTest.java","content":"class AppTest {}"}'
    verify = "sterion-build maven verify"
    submit = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
    commands = [
        'sterion-clarify {"questions":["What should be fixed?"]}',
        proposal(["App.java"], ["Compiles"]),
        edit,  # REVISE response did not grant approval.
        proposal(["App.java"], ["Compiles", "Handles invalid input"]),
        edit,
        verify,
        'sterion-clarify {"questions":["Should a test class be added?"]}',
        add_test,
        verify,
        submit,  # Previous approval and passed verification revoked.
        proposal(["AppTest.java"], ["Test passes"]),  # Cannot omit the already edited App.java.
        proposal(["App.java", "AppTest.java"], ["Handles invalid input", "Test passes"]),
        submit,
        add_test,
        verify,
        'sterion-review {"criteria":[{"index":1,"status":"met","evidence":"Synthetic behavior verified","paths":["App.java"]},{"index":2,"status":"met","evidence":"Synthetic test passed","paths":["AppTest.java"]}],"findings":[]}',
        submit,
    ]
    responses = [
        litellm.ModelResponse(choices=[{"message": {"content": f"```sterion_bash_command\n{command}\n```"}}])
        for command in commands
    ]
    transport = Mock(side_effect=responses)
    monkeypatch.setattr(litellm, "completion", transport)

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    # Exercise the actual clarification/review prompts with synthetic developer input.
    terminal = Terminal()
    monkeypatch.setattr(
        "sys.stdin",
        Terminal(
            "Reject invalid input\nREVISE: Include the failure behavior\n"
            "APPROVE\nAdd a test class\n" + ("APPROVE\n" if accept_replan else "CANCEL\n")
        ),
    )
    monkeypatch.setattr("sys.stderr", terminal)

    def sandbox_result(argv, **kwargs):
        if argv[-1] == "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT":
            return subprocess.CompletedProcess(argv, 0, stdout="COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\nDone")
        tree = Path(argv[argv.index("/workspace") - 1])
        assert "class Fixed" in (tree / "App.java").read_text()
        return subprocess.CompletedProcess(argv, 0, stdout="Synthetic verification passed")

    run.side_effect = sandbox_result
    env = EnterpriseEnvironment()
    trajectory = source.parent / "replanned-run.json"
    agent = WorkflowAgent(
        LitellmTextbasedModel(model_name="azure/example", cost_tracking="ignore_errors"),
        env,
        system_template="test",
        instance_template="{{task}}",
        mode="yolo",
        context={"context_class": "full"},
        output_path=trajectory,
        step_limit=20,
    )
    result = agent.run("Update validation")
    data = json.loads(trajectory.read_text())["info"]["workflow"]
    assert data["clarification_rounds"] == 2 and data["plan_requests"] == 3
    assert data["revision_feedback"] == ["Include the failure behavior"]
    assert data["clarifications"][1]["answer"] == "Add a test class"
    assert "Previous approval revoked:" in terminal.getvalue()
    assert "previously altered draft paths" in trajectory.read_text()
    assert (source / "App.java").read_text() == "class Original {}"
    assert not (source / "AppTest.java").exists() and not env.root.exists()
    assert "Reject invalid input" in str(transport.call_args_list[-1].kwargs["messages"][2])
    if accept_replan:
        assert result["exit_status"] == "Submitted"
        assert data["approved_plans"] == 2 and data["verified_commands"] == 1
        patch = Path(result["workspace_patch"]).read_text()
        assert "class Fixed" in patch and "AppTest.java" in patch
        assert run.call_count == 3 and transport.call_count == len(commands)
    else:
        assert result["exit_status"] == "WorkflowApprovalDenied" and "workspace_patch" not in result
        assert data["approved_plans"] == 1 and data["plan"] is None and data["verified_commands"] == 0
        assert run.call_count == 1 and transport.call_count == 12


def test_workflow_interaction_limits_revoke_approval(java_managed, monkeypatch):
    from sterion_agent.agents.workflow import MAX_CLARIFICATION_ROUNDS, MAX_PLAN_REQUESTS, CodingPlan, WorkflowAgent
    from sterion_agent.exceptions import InterruptAgentFlow
    from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel

    source, _, run, _, _ = java_managed
    model_policy = source.parent / "models.yaml"
    model_policy.write_text("models: [{model_name: 'azure/example', api_base: 'https://example.openai.azure.com'}]")
    monkeypatch.setenv("STERION_MODEL_POLICY_FILE", str(model_policy))
    propose = 'sterion-plan {"summary":"Fix","steps":["Edit"],"paths":["App.java"],"verification":["sterion-build maven verify"],"acceptance_criteria":["Compiles"]}'
    with EnterpriseEnvironment() as env:
        agent = WorkflowAgent(
            LitellmTextbasedModel(model_name="azure/example", cost_tracking="ignore_errors"),
            env,
            system_template="test",
            instance_template="{{task}}",
        )
        agent.workflow.plan = CodingPlan.parse(propose)
        agent.workflow.clarification_rounds = MAX_CLARIFICATION_ROUNDS
        with pytest.raises(InterruptAgentFlow) as error:
            agent._execute_workflow_action({"command": 'sterion-clarify {"questions":["What else?"]}'})
        assert error.value.messages[0]["extra"]["exit_status"] == "WorkflowClarificationLimit"
        assert agent.workflow.plan is None
        agent.workflow.plan = CodingPlan.parse(propose)
        agent.workflow.plan_requests = MAX_PLAN_REQUESTS
        with pytest.raises(InterruptAgentFlow) as error:
            agent._execute_workflow_action({"command": propose})
        assert error.value.messages[0]["extra"]["exit_status"] == "WorkflowPlanLimit"
        assert agent.workflow.plan is None
        run.assert_not_called()
