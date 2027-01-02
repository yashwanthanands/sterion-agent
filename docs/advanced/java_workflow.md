# Approved Java coding workflow (Phases 3.1–3.3)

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
   It may not execute arbitrary commands, edit files, or start builds. When
   requirements are ambiguous, it can ask the developer up to three targeted
   questions per clarification round (see below).
2. **Approval:** The model proposes a bounded JSON plan with a summary, steps,
   exact paths, observable acceptance criteria and one or more managed
   verification commands. The terminal displays the full plan and a SHA-256
   identifier. Type `APPROVE` to approve that exact plan, `REVISE: <feedback>`
   to request a revised plan, or `CANCEL` to abandon the draft. A missing
   terminal, EOF or rejection ends the session without exporting changes.
   The `--yolo` option does not bypass the approval.
3. **Implementation:** Only approved paths can be created, replaced or used
   for directory creation. Existing file policy restrictions still apply.
   Additional edit paths require a revised plan and fresh approval. Existing
   draft changes must be retained in the revised scope.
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
sterion-plan {"summary":"Update validation","steps":["Edit service","Update tests","Verify"],"acceptance_criteria":["Invalid input is rejected and unit tests pass"],"paths":["src/main/java/example/Service.java","src/test/java/example/ServiceTest.java"],"verification":["sterion-build maven verify"]}
```

An approval authorizes the plan's named scope, not the individual code changes;
the resulting patch still requires human review. Audit events contain the plan
identifier, decision and verification outcome, not source code or plan text.
The redacted trajectory contains the plan and workflow state; handle it as
potentially confidential.

## Requirement clarification and plan revision (0.3.2)

The workflow may request a real developer response with the reserved action:

```text
sterion-clarify {"questions":["Which response should invalid input return?","Should existing API behavior be preserved?"]}
```

The interactive terminal displays each question and reads one bounded
nonempty answer. Use `CANCEL` to stop the session. Blank input, EOF, an
unavailable terminal, oversized input or recognized sensitive content
fail closed. Never enter credentials or confidential material in these
prompts. Recognized secrets are not sent as answers, but redaction is
best-effort and cannot guarantee removal of unknown secrets.

The agent receives structured developer answers and revision feedback. These
are reinserted as user-context data on subsequent model queries, even after
context compaction, and retained in the redacted trajectory. Answers and
feedback are not authorization. A plan now requires a nonempty list of
`acceptance_criteria` in addition to the existing fields; those criteria
describe expected outcomes for human review, not independently proven test
coverage or semantic correctness.

After a valid clarification or replacement-plan request, any prior approval
is revoked and all passing verification records cleared. The current draft is
retained privately while the developer reviews the new plan. Every previously
altered file or created directory must be included in the revised plan's exact
paths (including changes reverted later); unused prior paths may be removed.
The terminal displays the previous approved plan identifier and retained
draft paths when reviewing a replacement plan. Until fresh approval is
received, edits, managed verification and submission are blocked. A rejected
or cancelled plan discards the draft without exporting a patch; no change is
made to the original repository.

Resource bounds: at most three clarification rounds per session, one to
three questions per round (300 characters each), 600 characters per answer
or revision feedback, and five valid plan-review requests per session.
Exceeding an interaction limit stops the session and discards the draft;
existing model and command limits remain in force. Audit events record
counts, plan identifiers and outcomes, not question/answer text or feedback.

## Limits and acceptance

This is a Phase 3.1–3.3 foundation, not a replacement for centrally enforced
enterprise governance. Existing agent modes remain available; administrators
must use the workflow mode for this approval lifecycle. The plan gate restricts
the action path, not the semantics of a proposed code change. A successful build
exit code does not prove the correctness or completeness of tests. Project
scripts and dependencies can affect build results; inspect the patch and
production/test changes independently.

Repository intelligence is paginated and statically inferred; refer to the
[Java repository intelligence guide](java_repository_analysis.md).
Automated code review, quality checks and centralized enforcement are
future improvements. This workflow does not add providers, credentials,
network access, automated PR creation or live deployment.

Offline tests exercise the planning gate, clarification, interactive revision,
scope restrictions, cancellation, stale-verification prevention and review
export using a simulated model and
sandbox; they do not certify live kernel isolation or real Java builds.
[Phase 2.6.6 acceptance](sandbox_acceptance.md) remains a release gate for
enterprise deployment.
