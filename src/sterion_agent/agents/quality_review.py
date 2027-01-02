"""Bounded changed-file checks and explicitly advisory model assessment."""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from sterion_agent.agents.java_analysis import _mask
from sterion_agent.environments.files import _parent, _path_parts, _read
from sterion_agent.environments.policy import CommandPolicyError, _unique_keys
from sterion_agent.utils.security import redact

REVIEW_PREFIX = "sterion-review "
SEVERITIES = ("critical", "high", "medium", "low")
BLOCKING = {"critical", "high"}
_MAX_FINDINGS = 40


def draft_digest(manifest: dict) -> str:
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def changed_paths(current: dict, original: dict) -> set[str]:
    return {p for p in current.keys() | original.keys() if current.get(p) != original.get(p)}


def _valid_text(value, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and value.isprintable()


def parse_assessment(command: str, criteria_count: int, current: dict, changed: set[str]) -> dict:
    if not command.startswith(REVIEW_PREFIX) or len(command) > 20000:
        raise CommandPolicyError("Invalid or oversized quality review request.")
    try:
        data = json.loads(command[len(REVIEW_PREFIX) :], object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise CommandPolicyError("Invalid quality review JSON.") from None
    if (
        not isinstance(data, dict)
        or set(data) != {"criteria", "findings"}
        or not isinstance(data["criteria"], list)
        or len(data["criteria"]) != criteria_count
        or not isinstance(data["findings"], list)
        or len(data["findings"]) > 10
    ):
        raise CommandPolicyError("Review requires one assessment per criterion and up to ten model findings.")
    indices = set()
    for row in data["criteria"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"index", "status", "evidence", "paths"}
            or type(row["index"]) is not int
            or not 1 <= row["index"] <= criteria_count
            or row["index"] in indices
            or not isinstance(row["status"], str)
            or row["status"] not in {"met", "not_met", "uncertain"}
            or not _valid_text(row["evidence"], 500)
            or not isinstance(row["paths"], list)
            or not 1 <= len(row["paths"]) <= 3
            or any(not _valid_text(p, 1000) or p not in current for p in row["paths"])
        ):
            raise CommandPolicyError("Invalid criterion assessment or evidence path.")
        for path in row["paths"]:
            _path_parts(path)
        indices.add(row["index"])
    for row in data["findings"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"severity", "path", "summary"}
            or not isinstance(row["severity"], str)
            or row["severity"] not in SEVERITIES
            or not _valid_text(row["path"], 1000)
            or row["path"] not in changed
            or not _valid_text(row["summary"], 300)
        ):
            raise CommandPolicyError("Invalid model review finding or path outside the change.")
        _path_parts(row["path"])
    if redact(data) != data:
        raise CommandPolicyError("Review contains potentially sensitive content; provide metadata-only evidence.")
    return data


def _read_version(root: Path, path: str, digest: str) -> str:
    with _parent(root, _path_parts(path)) as (fd, name):
        data, _ = _read(fd, name)
    if hashlib.sha256(data.encode("utf-8")).hexdigest() != digest:
        raise CommandPolicyError("Review input changed during inspection.")
    return data


def _static_findings(path: str, text: str):
    # No source snippets or matched values are included in results.
    if re.search(r"(?m)^(?:<{7}(?:\s|$)|={7}\s*$|>{7}(?:\s|$))", text):
        yield "high", "MERGE_CONFLICT", "Unresolved merge conflict marker."
    if path.endswith(".java"):
        code = _mask(text, strings=True)
        rules = (
            (
                "medium",
                "DIRECT_CONSOLE_LOG",
                r"\bSystem\.(?:out|err)\.print(?:ln|f)?\s*\(",
                "Prefer the project logging framework.",
            ),
            (
                "medium",
                "STACK_TRACE",
                r"\.printStackTrace\s*\(",
                "Review exception handling; avoid direct stack trace output.",
            ),
            ("medium", "EMPTY_CATCH", r"\bcatch\s*\([^)]*\)\s*\{\s*\}", "Empty catch block may hide failures."),
            (
                "high",
                "DISABLED_TEST",
                r"@(?:[\w.]+\.)?(?:Disabled|Ignore)\b",
                "Disabled test annotation requires correction.",
            ),
        )
        for severity, rule, pattern, summary in rules:
            if re.search(pattern, code):
                yield severity, rule, summary
        if re.search(r"\b(?:TODO|FIXME)\b", text):
            yield "low", "INCOMPLETE_MARKER", "Review TODO/FIXME marker."
    if Path(path).name == "pom.xml" and re.search(r"<(?:skipTests|maven\.test\.skip|skipITs)>\s*true\s*</", text, re.I):
        yield "high", "TEST_BYPASS", "Maven descriptor contains a literal test-skip setting."
    if Path(path).name in {"build.gradle", "build.gradle.kts"} and re.search(
        r"""\b(?:test|tasks\.test)\s*\{[^}]{0,4000}\benabled\s*=\s*false\b""", _mask(text, strings=False)
    ):
        yield "high", "TEST_BYPASS", "Gradle descriptor contains a literal disabled test task."


def review_draft(
    *,
    root: Path,
    baseline: Path,
    current: dict,
    original: dict,
    plan_sha256: str,
    assessment: dict,
    verification: list[str],
) -> dict:
    changed = changed_paths(current, original)
    findings = []
    for path in sorted(changed):
        if len(changed) > 30:
            findings.append(
                {
                    "source": "static",
                    "severity": "high",
                    "rule": "REVIEW_LIMIT",
                    "path": None,
                    "summary": "Changed-file count exceeds review limit.",
                }
            )
            break
        for location, manifest, label in ((baseline, original, "baseline"), (root, current, "draft")):
            if path not in manifest:
                continue
            try:
                content = _read_version(location, path, manifest[path][0])
            except (CommandPolicyError, OSError, UnicodeError):
                findings.append(
                    {
                        "source": "static",
                        "severity": "high",
                        "rule": "UNSCANNABLE",
                        "path": path,
                        "summary": f"Cannot safely inspect {label} version.",
                    }
                )
                continue
            # A patch can contain deleted/unchanged context lines containing an existing credential.
            if redact(content) != content:
                findings.append(
                    {
                        "source": "static",
                        "severity": "critical",
                        "rule": "POTENTIAL_SECRET",
                        "path": path,
                        "summary": f"Potential credential in {label} version; no value shown.",
                    }
                )
            if label == "draft":
                findings.extend(
                    {"source": "static", "severity": severity, "rule": rule, "path": path, "summary": summary}
                    for severity, rule, summary in _static_findings(path, content)
                )
    if any("/src/main/java/" in "/" + p for p in changed) and not any(
        any(f"/src/{kind}/java/" in "/" + p for kind in ("test", "integrationTest", "it")) for p in changed
    ):
        findings.append(
            {
                "source": "static",
                "severity": "medium",
                "rule": "NO_TEST_FILE_CHANGE",
                "path": None,
                "summary": "No conventional test source changed; check existing test adequacy.",
            }
        )
    findings.extend({"source": "model", **row} for row in assessment["findings"])
    counts = Counter(f["severity"] for f in findings)
    findings.sort(key=lambda f: SEVERITIES.index(f["severity"]))
    unmet = sum(row["status"] != "met" for row in assessment["criteria"])
    return redact(
        {
            "schema_version": 1,
            "status": "blocked" if unmet or any(counts[s] for s in BLOCKING) else "passed",
            "plan_sha256": plan_sha256,
            "draft_sha256": draft_digest(current),
            "changed_files": len(changed),
            "verification_commands": verification,
            "finding_counts": {s: counts[s] for s in SEVERITIES},
            "findings": findings[:_MAX_FINDINGS],
            "findings_truncated": len(findings) > _MAX_FINDINGS,
            "acceptance_assessments": sorted(assessment["criteria"], key=lambda row: row["index"]),
            "unmet_or_uncertain_criteria": unmet,
            "limitations": "Static heuristics and model self-assessment; not independent semantic, SAST, SCA or coverage certification.",
        }
    )


def review_observation(report: dict) -> str:
    """Return a complete bounded JSON summary, preserving blocker counts."""
    result = {
        k: v for k, v in report.items() if k not in {"findings", "acceptance_assessments", "verification_commands"}
    }
    result["criteria_status"] = [
        {"index": row["index"], "status": row["status"]} for row in report["acceptance_assessments"]
    ]
    result["findings"] = []
    for finding in report["findings"]:
        result["findings"].append(finding)
        if len(json.dumps(result, ensure_ascii=True)) > 7500:
            result["findings"].pop()
            result["findings_truncated"] = True
            break
    return json.dumps(result, ensure_ascii=True)
