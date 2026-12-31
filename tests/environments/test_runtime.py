import ctypes.util
import json
import os
import subprocess
import sys

import pytest

from sterion_agent.environments import policy, runtime
from sterion_agent.environments.policy import RUNTIME_DEFAULTS, CommandPolicyError


def test_runtime_defaults_and_tightening(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    monkeypatch.setattr(policy, "_policy_path", lambda: path)
    path.write_text(json.dumps({"allow": [], "approve": []}))
    assert policy.runtime_policy() == RUNTIME_DEFAULTS
    path.write_text(json.dumps({"allow": [], "approve": [], "runtime": {"pids": 32}}))
    assert policy.runtime_policy() == RUNTIME_DEFAULTS | {"pids": 32}


@pytest.mark.parametrize("value", [{"pids": True}, {"pids": 0}, {"pids": 129}, {"unknown": 1}, [], {"cpu_millis": 1}])
def test_invalid_limits(tmp_path, monkeypatch, value):
    path = tmp_path / "policy.json"
    monkeypatch.setattr(policy, "_policy_path", lambda: path)
    path.write_text(json.dumps({"allow": [], "approve": [], "runtime": value}))
    with pytest.raises(CommandPolicyError, match="runtime limits"):
        policy.runtime_policy()


def test_missing_cgroup_fails_closed(monkeypatch):
    monkeypatch.delenv("STERION_CGROUP_ROOT", raising=False)
    with pytest.raises(CommandPolicyError, match="delegated cgroup"):
        with runtime._cgroup(RUNTIME_DEFAULTS):
            pytest.fail("must not launch a command")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux seccomp only")
def test_seccomp_exports_filter():
    if not ctypes.util.find_library("seccomp"):
        pytest.skip("libseccomp not installed")
    with runtime._seccomp() as fd:
        assert len(fd.read()) > 0


def test_disk_limits_and_symlinks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big").write_bytes(b"x" * 8000)
    (root / "link").symlink_to(outside, target_is_directory=True)
    (root / "small").write_bytes(b"x")
    runtime._check_disk([root], 4096, 2)
    with pytest.raises(CommandPolicyError, match="resource limit"):
        runtime._check_disk([root], 4096, 1)
    (root / "big").write_bytes(b"x" * 8000)
    with pytest.raises(CommandPolicyError, match="resource limit"):
        runtime._check_disk([root], 4096, 10)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux subprocess supervision")
@pytest.mark.parametrize(
    ("code", "budget", "timeout", "expected"),
    [
        ("print('safe')", 100, 5, None),
        ("import sys; sys.stderr.write('x' * 10000)", 100, 5, CommandPolicyError),
        ("import time; time.sleep(10)", 100, 0.2, subprocess.TimeoutExpired),
        ("import os, time; os.close(1); os.close(2); time.sleep(10)", 100, 0.2, subprocess.TimeoutExpired),
    ],
)
def test_bounded_capture(code, budget, timeout, expected):
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env={},
    )

    def capture():
        return runtime._capture(process, timeout=timeout, max_output=budget, check=lambda: None, kill=lambda: None)

    if expected:
        with pytest.raises(expected):
            capture()
    else:
        assert capture().stdout == "safe\n"
    assert process.poll() is not None
    assert process.stdout.closed


@pytest.mark.skipif(not os.environ.get("STERION_TEST_CGROUP_ROOT"), reason="requires administrator-delegated cgroup v2")
def test_live_sandbox_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("STERION_CGROUP_ROOT", os.environ["STERION_TEST_CGROUP_ROOT"])
    monkeypatch.setattr(runtime, "runtime_policy", lambda: RUNTIME_DEFAULTS)
    argv = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--tmpfs",
        "/tmp",
        "--",
        "/usr/bin/true",
    ]
    assert runtime.run_sandbox(argv, timeout=15, writable_roots=[tmp_path]).returncode == 0
