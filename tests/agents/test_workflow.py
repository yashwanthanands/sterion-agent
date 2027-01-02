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
        state.require_submission(draft, original)
    state.verified[command] = draft
    state.require_submission(draft, original)
    with pytest.raises(CommandPolicyError, match="confined"):
        state.require_submission(draft | {"pom.xml": ("changed", False)}, original)
    with pytest.raises(CommandPolicyError, match="actual changes"):
        state.require_submission(original, original)
    with pytest.raises(CommandPolicyError, match="must pass"):
        state.require_submission({"src/App.java": ("newer", False)}, original)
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
