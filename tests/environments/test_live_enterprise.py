"""Opt-in, credential-free kernel and Java acceptance tests on a dedicated Linux runner."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from sterion_agent.environments.enterprise import EnterpriseEnvironment
from sterion_agent.environments.policy import RUNTIME_DEFAULTS, CommandPolicyError
from sterion_agent.environments.runtime import _cgroup

# This script runs only after the real sandbox health check. All workloads are bounded.
PROBE = """
import ctypes
import errno
import os
import resource
import subprocess
import sys
import time
from pathlib import Path

mode = sys.argv[1]
if mode == "write":
    Path("snapshot-only.txt").write_text("sandbox")
elif mode == "isolation":
    assert not Path(sys.argv[2]).exists(), "host sentinel visible"
    assert not Path(".git").exists(), "Git metadata exposed"
    assert "STERION_ACCEPTANCE_SENTINEL" not in os.environ
    assert os.environ["HOME"] == "/tmp"
    assert os.statvfs("/usr").f_flag & os.ST_RDONLY
    assert os.stat("/proc/self/ns/net").st_ino != int(sys.argv[3])
    assert {line.split(":")[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]} <= {"lo"}
    assert not Path("/sys/fs/cgroup").exists()
    status = Path("/proc/self/status").read_text()
    assert "Seccomp:\\t2" in status
    assert "CapEff:\\t0000000000000000" in status
    assert "NoNewPrivs:\\t1" in status
    libc = ctypes.CDLL(None, use_errno=True)
    assert libc.unshare(0) == -1 and ctypes.get_errno() == errno.EPERM
    Path("snapshot-only.txt").write_text("sandbox")
    assert sys.stdin.read() == ""
elif mode == "file":
    assert resource.getrlimit(resource.RLIMIT_FSIZE) == (1024**2, 1024**2)
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
    try:
        with open("bounded.bin", "wb") as stream:
            stream.write(b"x" * (2 * 1024**2))
    except OSError as exc:
        assert exc.errno == errno.EFBIG
    assert Path("bounded.bin").stat().st_size <= 1024**2
elif mode == "tmpfs":
    assert os.statvfs("/tmp").f_blocks * os.statvfs("/tmp").f_frsize <= 4 * 1024**2
elif mode == "cpu":
    started = time.monotonic()
    cpu_start = time.process_time()
    while time.monotonic() - started < 2:
        pass
    assert time.process_time() - cpu_start < 1.2
elif mode == "pids":
    children = []
    try:
        for _ in range(24):
            try:
                children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"]))
            except OSError as exc:
                assert exc.errno == errno.EAGAIN
                break
        else:
            raise AssertionError("PID cap did not reject bounded child creation")
    finally:
        for child in children:
            child.terminate()
        for child in children:
            child.wait(timeout=3)
elif mode == "memory":
    print("allocation-started", flush=True)
    # At most 128 MiB, with actual touched pages (no unbounded allocation).
    chunks = [bytearray(b"x" * (8 * 1024**2)) for _ in range(16)]
    print("allocation-completed", flush=True)
elif mode == "timeout":
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    time.sleep(10)
elif mode == "output":
    print("x" * 16384, flush=True)
else:
    raise AssertionError("unknown acceptance mode")
print("acceptance-ok", flush=True)
"""

POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <parent>
    <groupId>org.springframework.boot</groupId>
    <artifactId>spring-boot-starter-parent</artifactId>
    <version>4.0.0</version>
    <relativePath/>
  </parent>
  <groupId>test.sterion</groupId><artifactId>acceptance</artifactId><version>1.0.0</version>
  <properties><java.version>21</java.version></properties>
  <dependencies>
    <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter</artifactId></dependency>
    <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-test</artifactId><scope>test</scope></dependency>
  </dependencies>
</project>
"""
GRADLE = """plugins { id 'java' }
repositories { mavenCentral() }
java { toolchain { languageVersion = JavaLanguageVersion.of(21) } }
dependencies {
    implementation platform('org.springframework.boot:spring-boot-dependencies:4.0.0')
    implementation 'org.springframework.boot:spring-boot-starter'
    testImplementation 'org.springframework.boot:spring-boot-starter-test'
    testRuntimeOnly 'org.junit.platform:junit-platform-launcher'
}
test { useJUnitPlatform() }
"""
JAVA = """package test.sterion;
import org.springframework.boot.SpringBootVersion;
public class Version {
    public static String boot() { return SpringBootVersion.getVersion(); }
}
"""
JAVA_TEST = """package test.sterion;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertTrue;
class VersionTest {
    @Test void javaAndSpring() {
        assertTrue(Runtime.version().feature() == 21);
        assertTrue(Version.boot().startsWith("4."));
    }
}
"""


def _git(root, *args):
    subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Acceptance",
            "-c",
            "user.email=acceptance@example.invalid",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        },
    )


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "probe.py").write_text(PROBE)
    policy = tmp_path / "policy.json"
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
    monkeypatch.setenv("STERION_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("STERION_COMMAND_POLICY_FILE", str(policy))
    monkeypatch.setenv("STERION_AUDIT_FILE", str(tmp_path / "audit.jsonl"))

    def configure(commands, *, limits=None, java=None):
        config = {"allow": commands, "approve": [], "runtime": limits or {}}
        if java:
            config["java_build"] = java
        policy.write_text(json.dumps(config))
        _git(root, "init", "-q")
        _git(root, "add", ".")
        _git(root, "commit", "-qm", "synthetic acceptance fixture")

    return root, configure


@pytest.fixture
def delegated(monkeypatch):
    value = os.getenv("STERION_TEST_CGROUP_ROOT")
    if not value:
        pytest.skip("requires exclusive administrator-delegated cgroup v2 test subtree")
    assert sys.platform == "linux"
    root = Path(value).resolve(strict=True)
    assert root.is_relative_to("/sys/fs/cgroup") and root != Path("/sys/fs/cgroup")
    assert {"cpu", "memory", "pids"} <= set((root / "cgroup.subtree_control").read_text().split())
    assert not list(root.glob("sterion-*")), "test subtree must be exclusive and empty"
    monkeypatch.setenv("STERION_CGROUP_ROOT", str(root))
    yield root
    assert not list(root.glob("sterion-*")), "sandbox cgroup leaked after execution"


@pytest.mark.skipif(sys.platform != "linux", reason="enterprise Linux only")
def test_real_policy_denies_execution_without_delegation(project, monkeypatch):
    root, configure = project
    command = "python3 probe.py write"
    configure([command])
    monkeypatch.delenv("STERION_CGROUP_ROOT", raising=False)
    if not Path("/usr/bin/bwrap").is_file():
        with pytest.raises(CommandPolicyError, match="no host fallback"):
            EnterpriseEnvironment()
        return
    with EnterpriseEnvironment() as environment:
        result = environment.execute({"command": command})
        assert result["returncode"] == 126
        assert result["output"] == ""
        assert (
            "delegated cgroup" in result["exception_info"] or "seccomp filter unavailable" in result["exception_info"]
        )
        assert not (environment.root / "snapshot-only.txt").exists()
    assert not (root / "snapshot-only.txt").exists()


def test_live_cgroup_readback(delegated):
    limits = RUNTIME_DEFAULTS | {"cpu_millis": 200, "memory_mb": 64, "pids": 16}
    with _cgroup(limits) as child:
        assert (child / "cpu.max").read_text().strip() == "20000 100000"
        assert (child / "memory.max").read_text().strip() == str(64 * 1024**2)
        assert (child / "memory.swap.max").read_text().strip() == "0"
        assert (child / "pids.max").read_text().strip() == "16"
        assert "populated 0" in (child / "cgroup.events").read_text().splitlines()
    assert not child.exists()


def test_live_network_filesystem_environment_and_seccomp(project, delegated, tmp_path, monkeypatch):
    root, configure = project
    sentinel = tmp_path / "outside.txt"
    sentinel.write_text("synthetic host sentinel")
    monkeypatch.setenv("STERION_ACCEPTANCE_SENTINEL", "synthetic")
    command = shlex.join(["python3", "probe.py", "isolation", str(sentinel), str(os.stat("/proc/self/ns/net").st_ino)])
    configure([command])
    with EnterpriseEnvironment() as environment:
        result = environment.execute({"command": command})
        assert result["returncode"] == 0, result
        assert "acceptance-ok" in result["output"]
        assert (environment.root / "snapshot-only.txt").read_text() == "sandbox"
    assert not (root / "snapshot-only.txt").exists()
    assert sentinel.read_text() == "synthetic host sentinel"


@pytest.mark.parametrize(
    ("mode", "limits"),
    [
        ("file", {"file_mb": 1}),
        ("tmpfs", {"tmp_mb": 4}),
        ("cpu", {"cpu_millis": 200}),
        ("pids", {"pids": 16}),
    ],
)
def test_live_resource_enforcement(project, delegated, mode, limits):
    _, configure = project
    command = f"python3 probe.py {mode}"
    configure([command], limits=limits)
    with EnterpriseEnvironment() as environment:
        result = environment.execute({"command": command}, timeout=20)
        assert result["returncode"] == 0, result
        assert "acceptance-ok" in result["output"]


def test_live_memory_limit(project, delegated):
    _, configure = project
    command = "python3 probe.py memory"
    configure([command, "python3 -V"], limits={"memory_mb": 64})
    with EnterpriseEnvironment() as environment:
        assert environment.execute({"command": "python3 -V"})["returncode"] == 0
        result = environment.execute({"command": command}, timeout=20)
        assert result["returncode"] != 0, result
        assert "allocation-started" in result["output"], result
        assert "allocation-completed" not in result["output"]


@pytest.mark.parametrize(
    ("mode", "limits", "timeout", "message"),
    [
        ("timeout", {}, 4, "timed out"),
        ("output", {"output_kb": 1}, 15, "output limit exceeded"),
    ],
)
def test_live_abort_and_cleanup(project, delegated, mode, limits, timeout, message):
    _, configure = project
    command = f"python3 probe.py {mode}"
    configure([command], limits=limits)
    with EnterpriseEnvironment() as environment:
        result = environment.execute({"command": command}, timeout=timeout)
        assert result["returncode"] == 126 and result["output"] == "", result
        assert message in result["exception_info"], result
        assert not list(delegated.glob("sterion-*"))


@pytest.mark.parametrize(
    ("tool", "seed_env", "seed_key"),
    [
        ("maven", "STERION_TEST_MAVEN_REPOSITORY", "maven_repository"),
        ("gradle", "STERION_TEST_GRADLE_MODULES", "gradle_modules"),
    ],
)
def test_live_spring_boot_java21(project, delegated, tool, seed_env, seed_key):
    seed = os.getenv(seed_env)
    java_home = os.getenv("STERION_TEST_JAVA_HOME")
    if not seed or not java_home:
        pytest.skip(f"requires approved offline seed {seed_env} and STERION_TEST_JAVA_HOME")
    root, configure = project
    if tool == "maven":
        (root / "pom.xml").write_text(POM)
    else:
        (root / "build.gradle").write_text(GRADLE)
        (root / "settings.gradle").write_text("rootProject.name = 'acceptance'\n")
    for relative, contents in (
        ("src/main/java/test/sterion/Version.java", JAVA),
        ("src/test/java/test/sterion/VersionTest.java", JAVA_TEST),
    ):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents)
    command = f"sterion-build {tool} verify"
    configure(["sterion-build detect", command], java={"java_home": java_home, seed_key: seed, "timeout_seconds": 180})
    with EnterpriseEnvironment() as environment:
        detected = environment.execute({"command": "sterion-build detect"})
        assert detected["returncode"] == 0 and "Spring Boot marker: yes" in detected["output"]
        result = environment.execute({"command": command})
        assert result["returncode"] == 0, result
        assert ("BUILD SUCCESS" if tool == "maven" else "BUILD SUCCESSFUL") in result["output"]
        assert not (environment.root / "target").exists()
        assert not (environment.root / "build").exists()
    assert not (root / "target").exists()
    assert not (root / "build").exists()
