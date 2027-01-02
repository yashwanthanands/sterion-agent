import json

import pytest

from sterion_agent.agents.quality_review import parse_assessment, review_draft, review_observation
from sterion_agent.environments.policy import CommandPolicyError
from sterion_agent.environments.workspace import _manifest


def assessment(status="met", findings=None):
    return {
        "criteria": [{"index": 1, "status": status, "evidence": "Verification passed", "paths": ["App.java"]}],
        "findings": findings or [],
    }


@pytest.fixture
def trees(tmp_path):
    baseline, draft = tmp_path / "baseline", tmp_path / "draft"
    baseline.mkdir()
    draft.mkdir()
    (baseline / "App.java").write_text("class Original {}")
    (draft / "App.java").write_text("class Fixed {}")
    return baseline, draft


def review(trees, data):
    baseline, draft = trees
    original, current = _manifest(baseline), _manifest(draft)
    parsed = parse_assessment("sterion-review " + json.dumps(data), 1, current, {"App.java"})
    return review_draft(
        root=draft,
        baseline=baseline,
        current=current,
        original=original,
        plan_sha256="a" * 64,
        assessment=parsed,
        verification=["sterion-build maven verify"],
    )


def test_clean_review(trees):
    report = review(trees, assessment())
    assert report["status"] == "passed"
    assert not report["findings"]
    assert len(report["draft_sha256"]) == 64


@pytest.mark.parametrize("status", ["not_met", "uncertain"])
def test_unmet_criteria_block(trees, status):
    report = review(trees, assessment(status))
    assert report["status"] == "blocked"
    assert report["unmet_or_uncertain_criteria"] == 1


@pytest.mark.parametrize("severity", ["critical", "high", "medium", "low"])
def test_model_findings(trees, severity):
    report = review(trees, assessment(findings=[{"severity": severity, "path": "App.java", "summary": "Review issue"}]))
    assert report["status"] == ("blocked" if severity in {"critical", "high"} else "passed")
    assert report["finding_counts"][severity] == 1


@pytest.mark.parametrize("location", [0, 1])
def test_secret_in_baseline_or_draft_blocks_without_value(trees, location):
    (trees[location] / "App.java").write_text('class App { String password = "synthetic-private-value"; }')
    report = review(trees, assessment())
    assert report["status"] == "blocked"
    assert report["finding_counts"]["critical"] == 1
    assert "synthetic-private-value" not in json.dumps(report)


def test_java_checks_and_comment_masking(trees):
    (trees[1] / "App.java").write_text(
        'class App { @Disabled void foo() { try {} catch (Exception e) {} } // System.out.println("x");\n}'
    )
    report = review(trees, assessment())
    assert report["status"] == "blocked"
    assert {f["rule"] for f in report["findings"]} == {"DISABLED_TEST", "EMPTY_CATCH"}


def test_unscannable_file_blocks(trees):
    (trees[1] / "App.java").write_text("x" * 200000)
    report = review(trees, assessment())
    assert report["status"] == "blocked"
    assert report["findings"][0]["rule"] == "UNSCANNABLE"


@pytest.mark.parametrize(
    "change",
    [
        {"index": True},
        {"index": 2},
        {"status": "maybe"},
        {"paths": ["../App.java"]},
        {"paths": []},
        {"evidence": "password: synthetic-private-value"},
        {"evidence": "x" * 501},
    ],
)
def test_invalid_criterion(change):
    data = assessment()
    data["criteria"][0].update(change)
    with pytest.raises(CommandPolicyError):
        parse_assessment("sterion-review " + json.dumps(data), 1, {"App.java": ("hash", False)}, {"App.java"})


def test_bounded_observation(trees):
    report = review(trees, assessment())
    report["findings"] = [{"severity": "high", "summary": "x" * 300, "path": "y" * 1000}] * 40
    report["finding_counts"]["high"] = 40
    output = review_observation(report)
    assert len(output) <= 7500
    assert json.loads(output)["finding_counts"]["high"] == 40
    assert json.loads(output)["findings_truncated"]
