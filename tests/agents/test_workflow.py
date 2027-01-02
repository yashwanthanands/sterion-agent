import io
import json

import pytest

from sterion_agent.agents import get_agent_class
from sterion_agent.agents.workflow import PLAN_PREFIX, CodingPlan, WorkflowAgent, WorkflowState, request_plan_approval
from sterion_agent.environments.policy import CommandPolicyError, parse_command

BASE = {
    "summary": "Update Java class and test",
    "steps": ["Edit source", "Verify"],
    "paths": ["src/App.java", "src/AppTest.java"],
    "verification": ["sterion-build maven verify"],
    "acceptance_criteria": ["Application compiles and tests pass"],
}


def plan(**changes):
    return CodingPlan.parse(PLAN_PREFIX + json.dumps(BASE | changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"paths": ["../App.java"]},
        {"paths": [".git/config"]},
        {"paths": ["src/App.java", "src/App.java"]},
        {"verification": ["sterion-build maven test"]},
        {"verification": ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]},
        {"verification": ["sterion-build gradle verify ../outside"]},
        {"verification": ["sterion-build maven verify", "sterion-build maven 'verify'"]},
        {"summary": "bad\ntext"},
        {"steps": []},
        {"acceptance_criteria": []},
        {"acceptance_criteria": ["bad\ncriterion"]},
    ],
)
def test_invalid_plan(changes):
    with pytest.raises(CommandPolicyError):
        plan(**changes)


def test_plan_digest_and_agent_registration():
    first = plan()
    assert len(first.digest) == 64
    assert first.digest == plan().digest and first.digest != plan(summary="Different").digest
    assert get_agent_class("workflow") is WorkflowAgent


def test_workflow_approval_scope_and_fresh_validation():
    state = WorkflowState()
    original = {"src/App.java": ("old", False)}
    draft = {"src/App.java": ("new", False)}
    command = parse_command(BASE["verification"][0])
    with pytest.raises(CommandPolicyError, match="human-approved"):
        state.authorize_edit("src/App.java")
    with pytest.raises(CommandPolicyError, match="human-approved"):
        state.authorize_verify(command)
    state.plan = plan()
    with pytest.raises(CommandPolicyError, match="outside"):
        state.authorize_edit("pom.xml")
    with pytest.raises(CommandPolicyError, match="outside"):
        state.authorize_verify(("sterion-build", "gradle", "verify"))
    with pytest.raises(CommandPolicyError, match="must pass"):
        state.require_verified_draft(draft, original)
    state.verified[command] = draft
    state.require_verified_draft(draft, original)
    with pytest.raises(CommandPolicyError, match="confined"):
        state.require_verified_draft(draft | {"pom.xml": ("changed", False)}, original)
    with pytest.raises(CommandPolicyError, match="actual changes"):
        state.require_verified_draft(original, original)
    with pytest.raises(CommandPolicyError, match="must pass"):
        state.require_verified_draft({"src/App.java": ("newer", False)}, original)
    state.authorize_edit("src/App.java")
    assert state.verified == {}
    state.verified[command] = draft
    state.authorize_verify(command)
    assert state.verified == {}


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.mark.parametrize(
    ("answer", "approved"), [("APPROVE\n", True), ("approve\n", False), ("\n", False), ("", False)]
)
def test_exact_interactive_approval(monkeypatch, answer, approved):
    terminal = Terminal()
    monkeypatch.setattr("sys.stdin", Terminal(answer))
    monkeypatch.setattr("sys.stderr", terminal)
    candidate = plan()
    assert request_plan_approval(candidate) is approved
    assert candidate.digest in terminal.getvalue() and "src/App.java" in terminal.getvalue()


def test_noninteractive_approval_denied(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("APPROVE\n"))
    assert not request_plan_approval(plan())


@pytest.mark.parametrize("questions", [[], ["x"] * 4, ["same", "same"], ["bad\nquestion"], [42], ["x" * 301]])
def test_invalid_clarification(questions):
    from sterion_agent.agents.workflow import parse_clarification

    with pytest.raises(CommandPolicyError):
        parse_clarification("sterion-clarify " + json.dumps({"questions": questions}))


def test_clarification_answers_and_revision_input(monkeypatch):
    from sterion_agent.agents.workflow import PlanRevision, parse_clarification, request_clarification

    questions = parse_clarification('sterion-clarify {"questions":["What should happen?","How to test?"]}')
    terminal = Terminal()
    monkeypatch.setattr("sys.stdin", Terminal("Return 400\nUse unit tests\nREVISE: Include edge cases\n"))
    monkeypatch.setattr("sys.stderr", terminal)
    assert request_clarification(questions) == ("Return 400", "Use unit tests")
    assert request_plan_approval(plan()) == PlanRevision("Include edge cases")
    assert "What should happen?" in terminal.getvalue()


@pytest.mark.parametrize("answer", ["", "\n", "CANCEL\n", "x" * 601 + "\n", "password: synthetic-unsafe-value\n"])
def test_clarification_fails_closed(monkeypatch, answer):
    from sterion_agent.agents.workflow import request_clarification

    monkeypatch.setattr("sys.stdin", Terminal(answer))
    monkeypatch.setattr("sys.stderr", Terminal())
    assert request_clarification(("What response?",)) is None


def test_replan_clears_approval_and_retains_modified_paths():
    state = WorkflowState()
    state.plan = plan()
    prior = state.plan.digest
    state.touched_paths.add("src/new")
    original = {"src/App.java": ("old", False)}
    current = {"src/App.java": ("new", False)}
    state.verified[parse_command(BASE["verification"][0])] = current
    state.suspend_plan()
    assert state.previous_plan_sha256 == prior
    assert state.plan is None and not state.verified
    with pytest.raises(CommandPolicyError, match="human-approved"):
        state.authorize_edit("src/App.java")
    with pytest.raises(CommandPolicyError, match="previously altered"):
        state.require_retained_paths(plan(), current, original)
    revised = plan(paths=["src/App.java", "src/new", "src/AppTest.java"])
    assert state.require_retained_paths(revised, current, original) == ("src/App.java", "src/new")


def test_quality_review_required_and_invalidated():
    from sterion_agent.agents.quality_review import draft_digest

    state = WorkflowState()
    state.plan = plan()
    original = {"src/App.java": ("old", False)}
    draft = {"src/App.java": ("new", False)}
    command = parse_command(BASE["verification"][0])
    state.verified[command] = draft
    with pytest.raises(CommandPolicyError, match="passing quality review"):
        state.require_submission(draft, original)
    state.quality_review = {"status": "blocked", "plan_sha256": state.plan.digest, "draft_sha256": draft_digest(draft)}
    with pytest.raises(CommandPolicyError, match="passing quality review"):
        state.require_submission(draft, original)
    state.quality_review["status"] = "passed"
    state.require_submission(draft, original)
    state.quality_review["draft_sha256"] = draft_digest(original)
    with pytest.raises(CommandPolicyError, match="passing quality review"):
        state.require_submission(draft, original)
    state.authorize_verify(command)
    assert state.quality_review is None
    state.quality_review = {"status": "passed"}
    state.authorize_edit("src/App.java")
    assert state.quality_review is None
    state.quality_review = {"status": "passed"}
    state.suspend_plan()
    assert state.quality_review is None
