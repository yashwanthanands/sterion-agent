# Java repository intelligence (Phase 3.2)

Sterion 0.3.1 adds static, read-only repository intelligence to the opt-in
[approved Java workflow](java_workflow.md). It analyzes the committed Git
baseline, not uncommitted developer edits or generated build artifacts.
Nothing is compiled, downloaded or executed to construct this index.

## Inspection actions

The model uses the existing tool call or text action fence and a reserved
`sterion-inspect` JSON action, not a shell command. Start with:

```text
sterion-inspect {"view":"overview"}
```

| View | Information | Optional filters |
| --- | --- | --- |
| `overview` | Module, Java, role, and declaration counts; truncation/skip indicators | None |
| `modules` | Paths, build systems, Java and Spring Boot version hints, Maven module declarations, source/test file counts | `module`, `offset` |
| `java` | Packages/types, conventional source set, Spring component and mapping annotations, test annotations and candidate tests | `module`, `role`, `prefix`, `offset` |
| `dependencies` | Literal direct Maven and Gradle dependency declarations and scopes | `module`, `offset` |
| `paths` | Eligible tracked paths, including non-Java files | `prefix`, `offset` |

Examples:

```text
sterion-inspect {"view":"modules"}
sterion-inspect {"view":"java","module":"orders","role":"controller"}
sterion-inspect {"view":"java","role":"test"}
sterion-inspect {"view":"dependencies","module":"orders"}
sterion-inspect {"view":"paths","prefix":"orders/src","offset":20}
```

Use `.` for the root module. Path filters match an exact relative path or
directory prefix; no globs, absolute paths or traversal. Use the returned
`next_offset` for additional pages until it is null. The view is labeled
`committed_baseline` even after the draft has been edited.

## Java/Spring classification

The index associates Java files with their nearest discovered Maven POM or
Gradle build/settings descriptor, and recognizes conventional main, test and
integration-test source sets. It detects Spring Boot applications, REST and
MVC controllers, controller advice, services, repositories (including common
Spring Data interfaces), components, configuration and entities, as well as
mapping annotations and common JUnit/Spring test annotations.

Candidate tests are inferred by conventional class names (e.g.
`OrderServiceTest`, `OrderServiceTests`, `OrderServiceIT`) and matching module
and package. This is not measured test coverage and does not prove that a
test exercises the source file. No actual endpoint path literals, source
bodies or application configuration values are returned.

Maven POMs are parsed as XML without DTD/entity declarations. Gradle is
analyzed heuristically for static literal declarations, never evaluated.
Module membership, parent inheritance, effective versions, Gradle version
catalogs, custom source sets, profiles, generated code, dynamic dependency
declarations and custom annotations are not fully resolved. The reported
versions and dependencies are hints, not a resolved dependency graph or SBOM.

## Security and bounds

Inspection requires the existing enterprise file operation `read`.
Sterion rechecks this authorization for every query, including cached ones.
The workflow no longer sends an automatic path inventory before authorization.
Inspection does not allow edits, relax command policy, approve a plan,
run builds, or mark verification as successful.

The index uses descriptor-relative reads with no symlink following and the
same path protections and individual 128 KiB reads as controlled file actions.
Hidden and protected paths are not included; text is redacted before
extraction and results redacted before transport. No raw source, credentials
or filesystem paths outside the baseline are returned. Redaction remains
best-effort, not complete data loss prevention; use only approved repositories
and model endpoints.

Analysis is bounded to 128 build descriptors, 1,000 attempted descriptor/Java
reads, roughly 16 MiB of source text, 2,000 dependency declarations, and a
20-item / 8,000-character JSON page. Larger projects may return partial results;
the response indicates when scanning was truncated or files skipped.
Oversized individual metadata entries may be explicitly omitted. The
eligible-path inventory may be paged independently of the analyzed Java
subset. Inspection audit records contain outcomes only, not source or paths.

Offline tests use synthetic Maven/Gradle projects and mock model/sandbox
responses only at the existing integration boundary. Live Java and sandbox
acceptance remains required before enterprise deployment.
