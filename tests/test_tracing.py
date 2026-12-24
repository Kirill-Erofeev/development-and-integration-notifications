import json
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.observability import resolve_request_id


@pytest.mark.parametrize("value", [None, "", "x" * 129, "one two", "one\ntwo", "one\rtwo"])
def test_replace_bad_request_id(value):
    resolved = resolve_request_id(value)
    assert str(UUID(resolved)) == resolved


def test_repeated_header_is_ambiguous():
    with TestClient(create_app()) as client:
        response = client.get("/health", headers=[("X-Request-ID", "first"), ("X-Request-ID", "last")])
    chosen = response.headers["X-Request-ID"]
    assert str(UUID(chosen)) == chosen


def test_trace_retries_and_validation_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(tmp_path))
    body = {"message_id": str(uuid4()), "text": "synthetic input"}
    with TestClient(create_app()) as client:
        for request_id, payload, expected in (
            ("req-001", body, 201), ("req-002", body, 200), ("req-003", {}, 422)
        ):
            response = client.post("/notifications", json=payload, headers={"X-Request-ID": request_id})
            assert response.headers["X-Request-ID"] == request_id
            assert response.status_code == expected
    assert len(list((tmp_path / "messages").iterdir())) == 1
    events = [json.loads(row) for row in capsys.readouterr().err.splitlines()]
    for req, outcome in (("req-001", "created"), ("req-002", "duplicate")):
        trace = [e for e in events if e["request_id"] == req]
        assert [e["event"] for e in trace] == ["notification_received", f"notification_{outcome}"]
        assert all(e["message_id"] == body["message_id"] for e in trace)
    [error] = [e for e in events if e["request_id"] == "req-003"]
    assert error["level"] == "ERROR" and error["reason"] == "invalid_input"
    assert "message_id" not in error
