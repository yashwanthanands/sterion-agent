# Enterprise sandbox acceptance (Phase 2.6.6)

**Decision: CONDITIONAL GO for further offline development only; NO GO for enterprise rollout until live acceptance passes.**

This phase adds an opt-in, credential-free acceptance suite against the existing
0.2.5 enterprise runtime. It does not relax any policy or introduce a fallback.
All test repositories are synthetic; no actual customer code, model calls,
credentials, or external service endpoints are required. The suite is not a
penetration test or certification against all sandbox escapes.

## Current evidence (2027-01-02)

| Check | Result | Evidence |
| --- | --- | --- |
| Offline regression | PASS | 872 passed, 14 skipped, 0 failed; existing credential/container-dependent exclusions retained. |
| Fail-closed real enterprise entry point | PASS | An approved synthetic file-writing command is denied with no output or file modification when delegation is absent. |
| Linux cgroup v2 | BLOCKED | No `/sys/fs/cgroup` mount in the available execution environment. |
| Bubblewrap network namespace | BLOCKED | Minimal namespace probe returned `loopback: Failed to create NETLINK_ROUTE socket: Operation not permitted`. |
| Java 21 | PARTIAL | Host OpenJDK runtime reported 21.0.13.1, but `javac` was not installed. |
| Maven and Gradle | BLOCKED | Neither executable nor a pre-authorized offline seed was available. |
| Live network, filesystem, seccomp, resource and cleanup tests | NOT RUN | Tests require an explicitly delegated cgroup subtree. |
| Offline Spring Boot 4 Maven and Gradle builds | NOT RUN | Require the live sandbox, complete JDK 21 and tool-specific dependency seeds. |
| Sopra Steria Windows/WSL endpoint compatibility | NOT RUN | No approved physical workstation or managed Linux VM was available. |

A successful offline regression suite or a nonzero exit from a failing
Bubblewrap probe does not demonstrate isolation. The live cases are skipped
when no test cgroup is explicitly supplied; skipped cases are **not passes**.

## Administrator-run acceptance

Use a disposable, dedicated Linux machine or VM with no client data, provider
keys or production access. An administrator must provision user and network
namespace support, Bubblewrap, libseccomp, and a cgroup v2 working subtree with
CPU, memory and PID controllers delegated to the test account. Do not disable
endpoint security or grant broader host privileges merely to run Sterion.

The test subtree must be exclusive to these tests, empty of Sterion child
cgroups, and within `/sys/fs/cgroup` (not the mount root). The tests do not
enable controllers, mount host filesystems, or alter operating-system security
settings. Run sequentially, not with pytest-xdist, to make cleanup assertions
meaningful.

For the Java tests, install a complete administrator-managed JDK 21 under
`/usr/lib/jvm` and Maven/Gradle under `/usr/bin`. Provide dedicated, sanitized,
administrator-approved Maven `repository` and Gradle `modules-2` dependency
seeds containing Spring Boot 4.0.0, the Java/JUnit dependencies, required build
plugins and tool metadata. Use a Gradle version compatible with Java 21 and
Spring Boot 4. Do not pass personal caches, secrets, provider keys or production
repositories. Missing dependencies must be resolved by a separately authorized
offline-seed provisioning process, not by turning on sandbox networking.

Set the following variables to real administrator-approved paths:

| Variable | Required for |
| --- | --- |
| `STERION_TEST_CGROUP_ROOT` | All live tests |
| `STERION_TEST_JAVA_HOME` | Both Java build tests |
| `STERION_TEST_MAVEN_REPOSITORY` | Maven Java build test |
| `STERION_TEST_GRADLE_MODULES` | Gradle Java build test |

After installing the project's development dependencies from an approved source,
run the tests in an otherwise credential-free environment:

```bash
export STERION_GLOBAL_CONFIG_DIR="$(mktemp -d)"
export STERION_CONFIGURED=true
export LITELLM_LOCAL_MODEL_COST_MAP=True
export HF_HUB_OFFLINE=1
export HF_DATASETS_OFFLINE=1
python -m pytest -q -rs tests/environments/test_live_enterprise.py tests/environments/test_runtime.py
```

If the test cgroup is supplied but the runtime or actual enforcement fails,
the relevant tests fail rather than being silently skipped. Java cases skip
if their separate required variables are not provided. No live case may be
skipped as part of a full acceptance sign-off.

## Acceptance checklist

| Live case | Required outcome |
| --- | --- |
| Cgroup configuration | Kernel readback of CPU quota, memory, swap and PID limits; no leftover child cgroup. |
| Namespace and workspace | Distinct network namespace with loopback only; synthetic outside file and Git metadata inaccessible; source checkout unchanged. |
| Host environment and filesystem | Synthetic environment value absent; stdin closed; system runtime read-only; no cgroup mount in sandbox. |
| Syscall policy | Seccomp active, no effective capabilities, no-new-privileges, benign denied syscall returning EPERM. |
| File and tmpfs limits | Individual file writes capped and private tmpfs capacity bounded. |
| CPU and PIDs | Bounded CPU workload throttled; bounded child-process creation rejected by PID limit. |
| Memory | 64 MiB target rejects a bounded, page-touching 128 MiB allocation after a successful small command. |
| Timeout and output | Command terminated or rejected; no partial output returned and no leftover cgroup. |
| Maven and Gradle | Offline synthetic Spring Boot 4 Java 21 project compiles and executes a JUnit assertion; build artifacts do not escape the disposable build copy. |
| Enterprise workstation | Repeat the tests on the exact approved Linux/WSL or managed VM configuration. |

The tests intentionally limit resource consumption and do not attempt real
data exfiltration, exploit development, destructive writes or external
network calls. CPU timing is a bounded smoke test, not a benchmark.
Aggregate workspace disk monitoring is still sampling, not a hard quota;
a production filesystem quota and central policy/budget enforcement remain
deployment prerequisites.

Retain the pytest results (including skip reasons), kernel and tool versions,
runner configuration and review sign-off as evidence. Do not proceed to
enterprise rollout on a partial pass.
