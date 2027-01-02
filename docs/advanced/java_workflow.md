# Approved Java coding workflow (Phases 3.1–3.2)

Sterion 0.3.0 introduced the opt-in `workflow` agent for Java and Spring Boot
coding tasks. It layers a human-approved workflow over the existing enterprise
workspace, file operations, offline build policy and review-only patch export.
The existing default and interactive agents are unchanged.

## Start a task

First configure enterprise mode, approved models, budget, explicit command and
file policies, a committed Git workspace, a delegated cgroup v2 subtree, and
the administrator-approved Java 21 toolchain and offline dependency seeds.
See [global configuration](global_configuration.md) for those prerequisites.

On an authorized Linux runner with an interactive terminal:

```bash
sterion --agent-class workflow -t "Add validation to the service and update its unit tests"
```

The command policy must explicitly allow needed file operations
(`read`, `create`, `replace`, `mkdir`), the chosen `sterion-build detect` and
`sterion-build maven verify` or `sterion-build gradle verify` commands (including
any exact relative module arguments), and
`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`. The workflow itself does not grant
any of those permissions. It cannot be used in non-enterprise mode.

## Lifecycle

1. **Planning:** The agent can request bounded Java repository intelligence
   from the committed baseline, read approved files or detect build descriptors.
   It may not execute arbitrary commands, edit files, or start builds.
2. **Approval:** The model proposes a bounded JSON plan with a summary, steps,
   exact paths and one or more managed verification commands. The terminal
   displays the full plan and a SHA-256 identifier. Type `APPROVE` to approve
   that exact plan. A missing terminal, EOF or rejection stops the run without
   any implementation. The `--yolo` option does not bypass the approval.
3. **Implementation:** Only approved paths can be created, replaced or used
   for directory creation. Existing file policy restrictions still apply.
   Additional edit paths require a new session and a new approval.
4. **Verification:** Run the exact approved Maven `verify` or Gradle `verify`
   commands in separate, offline disposable build copies. Failed checks block
   submission. Every edit invalidates earlier verification, and each passing
   result is associated with a manifest of the exact draft.
5. **Review:** Submission is allowed only if the draft has modifications
   confined to approved paths and all approved verification commands passed on
   that exact draft. Existing export checks must still pass. The agent returns
   a review patch; the original checkout is not modified, committed or pushed.

The model communicates using its existing tool interface. For example, a plan
action (not a shell command) may be:

```text
sterion-plan {"summary":"Update validation","steps":["Edit service","Update tests","Verify"],"paths":["src/main/java/example/Service.java","src/test/java/example/ServiceTest.java"],"verification":["sterion-build maven verify"]}
```

An approval authorizes the plan's named scope, not the individual code changes;
the resulting patch still requires human review. Audit events contain the plan
identifier, decision and verification outcome, not source code or plan text.
The redacted trajectory contains the plan and workflow state; handle it as
potentially confidential.

## Limits and acceptance

This is a Phase 3.1–3.2 foundation, not a replacement for centrally enforced
enterprise governance. Existing agent modes remain available; administrators
must use the workflow mode for this approval lifecycle. The plan gate restricts
the action path, not the semantics of a proposed code change. A successful build
exit code does not prove the correctness or completeness of tests. Project
scripts and dependencies can affect build results; inspect the patch and
production/test changes independently.

Repository intelligence is paginated and statically inferred; refer to the
[Java repository intelligence guide](java_repository_analysis.md).
Clarification/replanning, multi-phase review and centralized enforcement are
future improvements. This workflow does not add providers, credentials,
network access, automated PR creation or live deployment.

Offline tests exercise the planning gate, scope restrictions, rejection,
stale-verification prevention and review export using a simulated model and
sandbox; they do not certify live kernel isolation or real Java builds.
[Phase 2.6.6 acceptance](sandbox_acceptance.md) remains a release gate for
enterprise deployment.
