import concurrent.futures
import json
import os
from unittest.mock import Mock

import pytest

from sterion_agent.models.policy import ModelPolicyError, enforce_request
from sterion_agent.utils.audit import AuditError, audit_event, audit_session, audited_model_call


@pytest.fixture
def audit_file(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "true")
    monkeypatch.setenv("STERION_AUDIT_FILE", str(path))
    monkeypatch.delenv("STERION_WORKSPACE_ROOT", raising=False)
    return path


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_sessions_model_usage_and_no_payload(audit_file, monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "test-secret-value")
    transport = Mock(
        return_value={
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            "content": "private-result",
        }
    )

    @audit_session
    def run():
        return audited_model_call(
            transport, model="azure/deployment", messages=[{"content": "private-prompt"}], api_key="test-secret-value"
        )

    run()
    run()
    data = records(audit_file)
    assert len(data) == 8
    assert [r["event"] for r in data[:4]] == [
        "session.started",
        "model.requested",
        "model.finished",
        "session.finished",
    ]
    assert len({r["session_id"] for r in data[:4]}) == 1
    assert data[0]["session_id"] != data[4]["session_id"]
    assert data[1]["correlation_id"] == data[2]["correlation_id"]
    assert data[2]["total_tokens"] == 7 and data[2]["provider"] == "azure"
    assert all(r["schema_version"] == 1 and r["timestamp"].endswith("+00:00") for r in data)
    assert not any(
        value in audit_file.read_text() for value in ("test-secret-value", "private-prompt", "private-result")
    )
    if os.name == "posix":
        assert audit_file.stat().st_mode & 0o077 == 0


def test_policy_and_transport_failure_metadata(audit_file, monkeypatch):
    monkeypatch.delenv("STERION_MODEL_POLICY_FILE", raising=False)
    with pytest.raises(ModelPolicyError):
        enforce_request("private-unapproved-model", {"api_key": "private-key"})
    transport = Mock(side_effect=ValueError("private-error"))
    with pytest.raises(ValueError):
        audited_model_call(transport, model="azure/deployment")
    assert [r["event"] for r in records(audit_file)] == ["policy.denied", "model.requested", "model.finished"]
    assert records(audit_file)[-1]["outcome"] == "error"
    assert "private-" not in audit_file.read_text()


def test_audit_failure_prevents_transport_and_rejects_workspace(audit_file, monkeypatch, tmp_path):
    transport = Mock()
    monkeypatch.setenv("STERION_AUDIT_FILE", str(tmp_path / "missing" / "audit.jsonl"))
    with pytest.raises(AuditError):
        audited_model_call(transport, model="azure/deployment")
    monkeypatch.setenv("STERION_AUDIT_FILE", str(audit_file))
    monkeypatch.setenv("STERION_WORKSPACE_ROOT", str(tmp_path))
    with pytest.raises(AuditError):
        audited_model_call(transport, model="azure/deployment")
    transport.assert_not_called()
    assert not audit_file.exists()


def test_audit_file_symlink_and_hardlink_refused(audit_file):
    outside = audit_file.parent / "outside"
    outside.write_text("protected")
    audit_file.symlink_to(outside)
    with pytest.raises(AuditError):
        audit_event("session.started")
    audit_file.unlink()
    os.link(outside, audit_file)
    with pytest.raises(AuditError):
        audit_event("session.started")
    assert outside.read_text() == "protected"


def test_concurrent_append_and_disabled_mode(audit_file, monkeypatch):
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: audit_event("session.started"), range(20)))
    data = records(audit_file)
    assert len(data) == len({r["correlation_id"] for r in data}) == 20
    monkeypatch.setenv("STERION_ENTERPRISE_MODE", "false")
    audit_event("session.started")
    assert records(audit_file) == data
