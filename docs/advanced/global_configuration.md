# Global configuration

!!! abstract "Configuring Sterion"

    * This guide shows how to configure the `sterion` agent's global settings (API keys, default model, etc.).
      Basically anything that is set as environment variables or similar.
    * You should already be familiar with the [quickstart guide](../quickstart.md).
    * For more agent specific settings, see the [yaml configuration file guide](yaml_configuration.md).

!!! tip "Setting up models"

    Setting up models is also covered in the [quickstart guide](../quickstart.md).

## Setting global configuration

All global configuration can be either set as environment variables, or in the `.env` file (the exact location is printed when you run `sterion`).
Environment variables take precedence over variables set in the `.env` file. Importing the package as a library does not print a startup banner. Configured global cost and call limits are printed by the coding and benchmark CLIs, not by library imports. Set `STERION_SILENT_STARTUP=1` to hide the CLI banner and limit summary; the legacy-configuration warning is separate and goes to stderr.

We provide several helper functions to update the global configuration.

For example, to set the default model and API keys, you can run:

```bash
sterion-extra config setup
```

or to update specific settings:

```
sterion-extra config set KEY VALUE
# e.g.,
sterion-extra config set STERION_MODEL_NAME "anthropic/claude-sonnet-4-5-20250929"
sterion-extra config set ANTHROPIC_API_KEY  # enter the key at the masked prompt
```

or to unset a key:

```bash
sterion-extra config unset KEY
# e.g.,
sterion-extra config unset ANTHROPIC_API_KEY
```

You can also edit the `.env` file directly and we provide a helper function for that:

```bash
sterion-extra config edit
```

To set environment variables (recommended for temporary experimentation or API keys):

```bash
export KEY="value"
# windows:
setx KEY "value"
```

## Credential handling (Phases 2.1 and 2.6.1)

Credential prompts are masked. Prefer `sterion-extra config set AZURE_OPENAI_API_KEY` (without a value argument) or an approved secret injection mechanism; never put real keys in CLI arguments, shell history, source control, prompts, or configuration shared with others.

Sterion filters recognised credential names (API keys, passwords, tokens, authorization headers, and related secrets) and known credential values from its command environment, logs and trajectories. Provider credentials remain available to model adapters in the parent process. Explicit credential variables in `environment.env` and `environment.forward_env` are also filtered. Commands that rely on such variables will need an approved alternative.

Phase 2.6.1 also masks common Spring Boot YAML and Java properties passwords (including multiline values), Maven XML credentials, JDBC user/password URLs, connection-string passwords, PEM private keys and common URL/Base64 encodings of known credential values. Built-in provider adapters redact prompt-bearing request fields before sending them, without rewriting provider authentication or routing parameters. Environment-variable references without literal defaults are preserved where recognised.

These safeguards are best-effort, not a security boundary: `.env` files still contain plaintext settings, credentials may exist in files or process memory, and local commands run with your privileges. Encoded or unknown secrets, third-party provider/SDK logs, custom execution adapters, deployment-defined secrets and existing output files are not guaranteed to be protected. Never run against sensitive customer data until approved isolation, credential storage and provider policies are in place. Review and sanitise artifacts before sharing.

## Models, keys, costs

!!! tip "See also"

    Read the [quickstart guide](../quickstart.md) first—it already covers most of this.

```bash
# Default model name
# (default: not set)
STERION_MODEL_NAME="anthropic/claude-sonnet-4-5-20250929"
```

To ignore errors from cost tracking checks (for example for free models), set:

```bash
# CAREFUL: This can lead to unmanaged spending!
STERION_COST_TRACKING="ignore_errors"
```

To register extra models to litellm (see [local models](../models/local_models.md) for more details), you can either specify the path in the agent file, or set

```bash
LITELLM_MODEL_REGISTRY_PATH="/path/to/your/model/registry.json"
```

Global cost limits:

```bash
# Global limit on number of model calls (0 = no limit)
# (default: 0)
STERION_GLOBAL_CALL_LIMIT="100"

# Global cost limit in dollars (0 = no limit)
# (default: 0)
STERION_GLOBAL_COST_LIMIT="10.00"

# Number of retry attempts for model API calls
# (default: 10)
STERION_MODEL_RETRY_STOP_AFTER_ATTEMPT="10"
```

## Enterprise model and provider policy

Sterion can enforce an explicit allowlist of model deployments and their endpoints before model requests. It is opt-in: ordinary usage is unchanged when enterprise mode is disabled. When enabled, an absent, unreadable, invalid or empty policy denies model access rather than falling back to a public provider.

Set these environment variables in a trusted managed environment:

```bash
export STERION_ENTERPRISE_MODE=true
export STERION_MODEL_POLICY_FILE=/path/to/approved-models.yaml
export STERION_MODEL_NAME=azure/example-deployment
```

Example policy (illustrative endpoints only; replace with your administrator-approved deployments):

```yaml
models:
  - model_name: azure/example-deployment
    api_base: https://example.openai.azure.com
  - model_name: azure_ai/example-deployment
    api_base: https://example.services.ai.azure.com/models
  - model_name: hosted_vllm/org/model
    api_base: https://models.example.org/v1
  - model_name: ollama_chat/qwen2.5-coder
    api_base: http://127.0.0.1:11434
```

- Only explicit `azure`, `azure_ai`, `hosted_vllm`, `ollama` and `ollama_chat` model identifiers are supported. There is no implicit approval, wildcard or public-provider fallback.
- Each entry binds an exact model identifier to an exact endpoint (trailing slashes are normalized). HTTPS is required except for local loopback endpoints outside Azure.
- Only the built-in LiteLLM completion, text-based and Responses adapters are permitted. Model configuration and per-request options cannot override the approved endpoint, select another model/provider, add fallbacks, or supply an alternate client. The policy is checked again before each request.
- Existing provider credentials and authentication are unchanged. Do not store credentials in the policy. For restricted environments, set `LITELLM_LOCAL_MODEL_COST_MAP=True` to use LiteLLM's bundled cost metadata. Custom deployments may require explicit context-window and cost-tracking configuration as described in [local models](../models/local_models.md).

This is an application-level governance control, not a network sandbox or a tamper-resistant administrator boundary. Protect the policy file and environment settings from untrusted changes; enforce network egress, identity and resource access separately. The example does not certify any provider or endpoint as approved by Sopra Steria.

## Enterprise command execution policy

When `STERION_ENTERPRISE_MODE=true`, Sterion selects the dedicated `enterprise` execution environment instead of the normal local shell. Other environment adapters and custom agents are rejected. This does not change non-enterprise usage.

Enterprise execution requires Linux (or a compatible, administrator-approved WSL Linux environment) and `/usr/bin/bwrap` with support for user, PID and network namespaces and `--disable-userns`. If the sandbox cannot start, commands are not executed on the host. The model still runs outside the command sandbox under the [enterprise model and provider policy](#enterprise-model-and-provider-policy).

Configure an approved Git source checkout and administrator-managed command policy outside that checkout:

```bash
export STERION_ENTERPRISE_MODE=true
export STERION_WORKSPACE_ROOT=/home/developer/work/sterion-project
export STERION_COMMAND_POLICY_FILE=/etc/sterion/commands.json
```

The policy is JSON, with two required command lists, an optional file-operation list, and an optional Java build configuration. Example (review before using):

```json
{
  "allow": ["pwd", "ls -la", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
  "approve": ["ls", "grep", "git", "python3", "sterion-build"],
  "file_operations": ["read", "mkdir", "create", "replace"]
}
```

- `allow` authorizes only an exact command argument vector (quoting and argument spacing are normalized). `approve` lists executable names for explicit, one-time human approval of other invocations. Anything else is denied. Missing or malformed policies deny execution. Policies are reloaded at execution time.
- Approval requires an interactive terminal and typing `APPROVE`. Agent-supplied approval flags, `--yolo`, existing action whitelists, and unattended runs cannot bypass this check. The ordinary interactive confirmation is replaced by the enterprise policy when enterprise mode is enabled.
- Commands are a single executable with literal arguments, resolved under `/usr/bin`. Shell chaining, pipes, redirections, shell expansion, direct shell launch and direct invocation of blocked tools (including `sudo`, `rm`, `dd`, `mount`, and common network clients) are not supported. Use individual commands. A permitted interpreter or build tool can still execute repository code and modify or delete workspace files; approve such commands carefully. This is not a universal destructive-operation detector.
- A fresh, disposable committed Git snapshot is mounted writable at `/workspace`; the original checkout and its Git metadata are never mounted. System runtime directories are read-only, `/tmp` is ephemeral, and host home/config directories, credentials, and command network access are not forwarded. Nested mounts, special files and multiply linked files are rejected. The working directory must resolve inside the disposable snapshot. Existing configured environment variables are ignored in enterprise mode.
- The sandbox intentionally does not mount host user tool caches, arbitrary tool paths, secrets or the full `/etc`. Managed Java builds use the dedicated offline build interface below. Downloads are not supported in commands. Check tool compatibility and namespace enforcement on the target Linux host before production use.

The administrator must control the environment variables, policy files, workspace and runtime software. The policy is not a defence against a user who can modify the Sterion process, its environment or kernel, or a concurrently modified host workspace. Do not mount sensitive data in the workspace. Resource quotas and enterprise audit logging are separate controls.

## Enterprise file operations (Phase 2.6.2)

The existing command argument (or text action fence) accepts a reserved `sterion-file ` prefix followed by a JSON object. These are internal operations, not executable shell commands. They are disabled by default: administrators must list each permitted operation in the optional `file_operations` policy list. Existing policies remain valid and do not gain file access automatically. The policy is reloaded for every operation. Authorized file operations do not require separate interactive confirmation.

Examples (paths are relative to the approved workspace root, not the command working directory):

```text
sterion-file {"operation":"read","path":"src/main/java/App.java","start_line":1,"end_line":80}
sterion-file {"operation":"mkdir","path":"src/main/java/example"}
sterion-file {"operation":"create","path":"src/main/java/example/App.java","content":"class App {}\n"}
sterion-file {"operation":"replace","path":"src/main/java/App.java","old_text":"oldName","new_text":"newName"}
```

- Read and edit support regular UTF-8 text files up to 128 KiB. Read results are redacted before optional inclusive line-range selection (line numbers refer to the redacted text), with at most 8,000 characters returned. Use smaller line ranges if needed.
- Create never overwrites; replace requires exactly one non-empty matching fragment and publishes the updated file atomically, preserving ordinary permission bits. Parent directories must exist; mkdir creates one directory. No deletion, binary editing, permission changes or shell execution is provided.
- Absolute paths, traversal, hidden paths (including Git/IDE metadata), symlinks, hard links, special files, nested mounts, common credential filenames and selected build-wrapper/config paths are denied. These are descriptor-relative host file operations, not commands running inside Bubblewrap.
- File events contain operation identifiers and decisions, never paths or contents. The existing credential redactor applies to returned text and saved agent history. It is not complete DLP.
- These restrictions apply to the file interface only. Other allowed commands may still change repository files, and repository source or build code can execute later. Use a disposable, non-sensitive workspace, avoid concurrent host modifications and review every diff before execution or merge. Workspace isolation protects the original checkout; managed Java builds use an additional validation copy.

## Disposable Git workspace and review (Phase 2.6.3)

Enterprise mode requires a Linux Git checkout with a valid committed HEAD and `/usr/bin/git`.
Each enterprise environment creates an independent temporary snapshot of that commit. It is not a
linked `git worktree`: linked worktrees share Git configuration, refs and object storage. The
agent receives only committed regular file bytes and ordinary executable bits; untracked files,
staged and unstaged changes, Git history, hooks and Git configuration are never copied.
Git operations used to prepare the snapshot have a minimal environment, no network protocol,
no optional locks, and do not run checkout filters or hooks. Committed secrets are still sensitive:
use an approved repository without confidential material.

- The source must be the checkout root. Snapshots reject symlinks, submodules and unsupported
  paths, and are bounded to 10,000 files and 128 MiB of committed content.
- The baseline is kept outside the mounted workspace. The sandbox sees only the disposable
  working copy. The agent cannot run repository-local Git commands because no Git metadata
  is mounted; `cwd` must be relative to the snapshot.
- Successful agent completion exports a **private review patch** and a `base-commit.txt` file
  to a uniquely named `workspace-review-*` directory in the global configuration directory.
  The CLI prints the patch location and base commit; the trajectory records these identifiers.
  No patch is written if there are no changes. Failed, interrupted or denied runs are discarded.
- Review export rejects changes to protected paths (e.g. Git metadata, hidden directories,
  credential names and selected build wrappers), symlinks, hard links, special files, binary/non-UTF-8
  changes and new executable mode bits. It includes ordinary text additions, modifications and
  deletions, including untracked files generated inside the snapshot. Clean up unwanted build
  outputs before submission. Patches may contain confidential source text; do not share them
  without review.
- The environment is single-use. Agent runs clean it up on completion or exception; library
  callers performing direct operations must use `with EnterpriseEnvironment(...) as env:`
  or call `env.close()`. Forced process termination can leave a private temporary directory;
  remove stale `/tmp/sterion-session-*` directories only after confirming they are inactive.
- Trajectory output must be outside the source checkout and temporary session directory.

**Sterion never applies a patch, changes the original branch, stages or commits source files.**
An authorized developer must inspect the complete patch and verify that the original HEAD matches
`base-commit.txt`, and that the target checkout is clean before testing applicability locally:

```bash
git status --short
git rev-parse HEAD
git apply --check -p2 /absolute/path/to/changes.patch
```

Only after reviewing the entire patch and confirming the target state, the developer may manually
run `git apply -p2 /absolute/path/to/changes.patch` and inspect `git diff`. The extra prefix
stripping is required because patches compare the isolated baseline and working directories.
Review does not guarantee generated code is safe to build or run.

This isolation assumes the administrator controls the source, process and runtime; it does not
defend against a hostile concurrent host process or compromised Git/kernel. Live namespace
enforcement and resource limits are separate controls.

## Managed Java 21, Maven and Gradle builds (Phase 2.6.4)

The enterprise mode supports a reserved `sterion-build` command. It is not a host executable.
It detects project descriptors and validates the current disposable draft in a second temporary
copy. Compilation, unit tests and verification use fixed offline commands; build outputs and
build-script mutations are discarded, so compiled classes and test reports cannot enter the
review patch. The model receives redacted build output and return codes for analysis and correction.

Example administrator-managed command policy (replace the paths with approved runtime and
dependency seed paths):

```json
{
  "allow": ["sterion-build detect", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
  "approve": ["sterion-build", "ls", "grep"],
  "file_operations": ["read", "create", "replace", "mkdir"],
  "java_build": {
    "java_home": "/usr/lib/jvm/java-21-openjdk-amd64",
    "maven_repository": "/opt/sterion/dependencies/repository",
    "gradle_modules": "/opt/sterion/dependencies/modules-2",
    "timeout_seconds": 180
  }
}
```

`java_build` is optional and absent by default. A build needs both a valid configuration and
explicit command authorization. The administrator can list exact invocations in `allow` for
unattended validation; `approve` requires interactive approval for each invocation. Detection
does not need a configured runtime but still requires command authorization.

| Agent action | Fixed operation |
| --- | --- |
| `sterion-build detect` | Identify Maven/Gradle descriptors and a Spring Boot marker |
| `sterion-build maven compile` | Maven offline compile |
| `sterion-build maven test` | Maven offline test |
| `sterion-build maven verify` | Maven offline verify |
| `sterion-build gradle compile` | Gradle offline classes |
| `sterion-build gradle test` | Gradle offline test |
| `sterion-build gradle verify` | Gradle offline check |

An optional final root-relative project directory supports multi-module layouts, for example
`sterion-build maven test services/orders`. No arbitrary properties, task names, flags, shell
operators or absolute project paths are accepted. Direct `mvn` and `gradle` invocations are
denied in enterprise mode; migrate older policies to `sterion-build`. Repository wrappers
(`mvnw` and `gradlew`) are never launched by the managed interface. Other independently
approved interpreters remain capable of executing code within their isolated command sandbox.

- Provision a complete Java 21 JDK (including `javac`) under `/usr/lib/jvm` and Java-21-compatible
  Maven and Gradle distributions exposed as `/usr/bin/mvn` and `/usr/bin/gradle`. Use approved
  installations that work with the narrow sandbox mounts. No tools are installed or downloaded
  by Sterion. Only the Java configuration and public Java trust-store directories under
  `/etc` are mounted read-only where present; host Maven settings are not mounted.
- At least one dependency seed must be configured. Provide the approved Maven **repository**
  directory or Gradle **modules-2** dependency-cache directory, not a user's complete `.m2`
  or `.gradle` home. The seeds must contain all required dependency/plugin metadata and artifacts
  for the exact project and tool versions. Provision them separately under administrator control;
  no repository credentials, init scripts, private keys or user configuration should be present.
- A private, writable copy of the selected seed is made for every build, bounded to 100,000 files
  and 2 GiB. Links, special files and nested mounts are denied. Original caches are not mounted
  and are never updated by the agent. Maven is given generated empty offline settings and an
  explicit local repository; Gradle is given an isolated user home, offline mode and no persistent
  daemon/build cache. Missing dependencies fail rather than falling back to network downloads.
- The project must have a supported descriptor. Maven launch configuration
  (`.mvn/maven.config`, `.mvn/jvm.config`, `.mvn/extensions.xml`) is rejected to prevent
  overrides of the managed invocation. Maven and Gradle build code and plugins are still
  executable code: approve only reviewed projects and dependency seeds. A successful build
  does not imply a safe application or complete tests.
- An independent build timeout defaults to 180 seconds and must be between 1 and 900 seconds.
  Each invocation runs with a cleared host environment and the existing isolated network,
  process and filesystem namespaces. A build failure returns redacted diagnostics; the agent
  can edit the draft and retry. Build outputs are never interpreted as task-completion signals.
- Audit events record the selected build system, goal, outcome and return code, but not project
  paths, cache contents or build logs. The source checkout and review-only patch semantics
  remain unchanged. Native Windows execution, actual tool compatibility, offline cache
  completeness and live sandbox isolation require validation on the approved target host.

## Enterprise audit logging

Enterprise mode writes metadata-only JSON Lines audit events to `audit.jsonl` in the global configuration directory. Set `STERION_AUDIT_FILE` to an absolute path to use a separate administrator-managed destination. The parent directory must already exist. On POSIX the file must be owned by the executing user with private permissions (0600 on creation); symlinks, hard links and audit files inside the workspace or at policy/configuration paths are rejected. If the audit sink is unavailable, new model requests and commands fail closed.

Each event includes a schema version, UTC timestamp, session ID, correlation ID, and event name. Agent runs create unique sessions; standalone library calls use a process session. Model attempts record the approved model/provider and available token counts, and command events record authorization, approval decisions, completion status and return codes. File events record operation names and decisions without paths or content. Workspace events record creation, base commit, review outcome/change count and cleanup without file paths or content. Provider and environment policy denials are recorded. Correlation IDs connect the start and outcome of each operation. Logs exclude prompts, responses, raw command arguments, command output, credentials, endpoints and exception messages. Existing credential redaction applies to the remaining metadata.

The local file is append-only from Sterion's perspective, not tamper-proof or centrally managed. Forward it to an administrator-controlled SIEM collector with appropriate access controls, retention and rotation. A failed outcome write after a provider or command has already run cannot undo that action. These events are not a replacement for provider billing or host security logs.

## Enterprise cost and usage governance

Configure optional process-wide enterprise limits before the first enterprise model request. Unset limits are disabled. Values must be positive; malformed settings fail closed. These limits apply to all approved LiteLLM adapters, context compaction, and retry attempts, independently of the ordinary agent step and cost settings.

```bash
export STERION_ENTERPRISE_CALL_LIMIT=100
export STERION_ENTERPRISE_COST_LIMIT_USD=10.00
export STERION_ENTERPRISE_REQUEST_RESERVE_USD=0.50
export STERION_ENTERPRISE_MAX_OUTPUT_TOKENS=4096
```

- The call limit checks before transport and counts each attempted Sterion model request, including failures. The output limit injects a completion/Responses API limit if omitted and rejects larger or conflicting explicit limits. With governance enabled, LiteLLM and SDK retry settings are set to zero; Sterion retries are individually counted. Provider-side retries and token-cap enforcement remain provider-dependent.
- The cost limit requires a positive per-request USD reservation no greater than the total limit. Select a conservative upper bound for **every** allowed deployment, taking into account its maximum input/output and pricing. A lock reserves funds before the request, including concurrent requests. Successful requests reconcile against LiteLLM's calculated cost; failures retain the full reservation, and unknown, zero or above-reservation reported costs halt further requests. Free/local models can use call-only limits when reliable cost information is unavailable.
- In enterprise mode, custom LiteLLM pricing registries must be selected through the administrator-managed `LITELLM_MODEL_REGISTRY_PATH` and reside outside the workspace; agent configuration cannot select another registry.
- Audit events include budget decisions, reservations, settled estimates and available token counts. Changes to budget settings require a process restart; the ledger is in-memory and shared within a process, not across workers, machines or restarts.

Cost reservations are not a hard guarantee of provider billing: an incorrect reservation, stale price metadata, provider-side retries or billing outside Sterion can exceed the configured estimate. Use provider quotas and centrally enforced billing limits for production. The existing `STERION_GLOBAL_*` and agent limits remain unchanged; the enterprise limits add pre-request checks. No currency conversion or paid connectivity checks are performed by the policy.

## Default config files

```bash
# Set a custom directory for agent config files in addition to the builtin ones
# This allows to specify them by names
STERION_CONFIG_DIR="/path/to/your/own/config/dir"

# Config path for sterion run script
# (default: package_dir / "config" / "sterion.yaml")
STERION_CONFIG_PATH="/path/to/your/own/config"

# Custom style path for trajectory inspector
# (default: package_dir / "config" / "inspector.tcss")
STERION_INSPECTOR_STYLE_PATH="/path/to/your/inspector/style.tcss"
```

### Settings for environments

```bash
# Path/name to the singularity/apptainer executable
# (default: "singularity")
STERION_SINGULARITY_EXECUTABLE="singularity"

# Path/name to the docker executable
# (default: "docker")
STERION_DOCKER_EXECUTABLE="docker"

# Path/name to the bubblewrap executable
# (default: "bwrap")
STERION_BUBBLEWRAP_EXECUTABLE="bwrap"
```

## Default run files

```bash
# Default run script entry point for the main CLI
# (default: "sterion_agent.run.sterion")
STERION_DEFAULT_RUN="sterion_agent.run.sterion"
```

{% include-markdown "_footer.md" %}

### Enterprise sandbox runtime limits (0.2.5)

External enterprise commands and offline Java builds now require Linux, Bubblewrap
(with `--size` and `--seccomp`), libseccomp.so.2, and an administrator-delegated
cgroup v2 subtree. Set `STERION_CGROUP_ROOT` to the absolute path of that dedicated
subtree below `/sys/fs/cgroup`; its `cgroup.subtree_control` must already enable
`cpu`, `memory` and `pids`. Sterion never enables controllers or changes host
system configuration. It creates a fresh child per invocation, verifies the
limits, runs a bounded sandbox health probe, and kills and verifies the empty
child cgroup on exit. Missing support or a failed probe prevents execution;
there is no host fallback. A cleanup failure stops the session.

The optional `runtime` object in the existing command policy can tighten these
ceilings (positive integers only; CPU minimum 10 millicores):

| Policy key | Default |
| --- | ---: |
| `memory_mb` | 2048 |
| `cpu_millis` | 2000 |
| `pids` | 128 |
| `file_mb` | 128 |
| `tmp_mb` | 256 |
| `output_kb` | 256 |
| `command_timeout_seconds` | 120 |
| `build_timeout_seconds` | 900 |
| `workspace_mb` | 128 |
| `build_mb` | 3072 |
| `workspace_entries` | 20000 |
| `build_entries` | 150000 |

CPU is a throttled rate, not a cumulative CPU-time budget. Memory swap is disabled,
core dumps are disabled, and open files are limited to 512. The private tmpfs
has a hard size limit; individual file writes have a kernel file-size limit.
Writable workspace/build trees are sampled before, during and after each command;
this is **not** a hard aggregate filesystem quota and bursts between samples can
exceed it. Administrators must supply filesystem quotas for production.
The syscall denylist is defense in depth, not a complete syscall allowlist.
Output above the cap is discarded rather than returning incomplete unredacted
data. Existing file-operation and workspace export limits still apply.

The current local ceiling is not a centrally enforced organization policy. Live
kernel verification on a suitable Linux runner is required before enterprise
rollout. For the opt-in offline smoke test set `STERION_TEST_CGROUP_ROOT` to an
administrator-delegated test subtree and run `pytest tests/environments/test_runtime.py`.

## Centralized gateway mode (0.4.0)

For the separate administrator-hosted gateway, see the
[centralized model gateway guide](model_gateway.md). It adds central model
allowlists, persistent estimated EUR spend, developer quotas and metadata-only
accounting; it does not replace the existing local sandbox and approval gates.
