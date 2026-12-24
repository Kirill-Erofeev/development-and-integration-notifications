import json
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from app.main import create_app


def sample(text, name, **labels):
    return sum(
        entry.value
        for family in text_string_to_metric_families(text)
        for entry in family.samples
        if entry.name == name and labels.items() <= entry.labels.items()
    )


def test_metrics_logs_and_correlation(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(tmp_path))
    key = str(uuid4())
    request_id = str(uuid4())
    body = {"message_id": key, "text": "synthetic input"}
    with TestClient(create_app(), client=("127.0.0.1", 35000)) as client:
        before = client.get("/metrics")
        assert before.status_code == 200
        assert 'notification_files_created_total 0.0' in before.text
        for status, data in (
            (201, body), (200, body), (409, {**body, "text": "changed"}), (422, {})
        ):
            result = client.post("/notifications", json=data, headers={"X-Request-ID": request_id})
            assert result.status_code == status
            assert result.headers["X-Request-ID"] == request_id
        unknown = client.get("/" + key)
        assert unknown.status_code == 404
        assert str(UUID(unknown.headers["X-Request-ID"])) == unknown.headers["X-Request-ID"]
        after = client.get("/metrics").text
    for value in (key, request_id, body["text"]):
        assert value not in after
    assert sample(after, "notification_files_created_total") == 1
    for outcome in ("created", "duplicate", "conflict", "error"):
        assert sample(after, "notification_requests_total", outcome=outcome) == 1
    labels = {"service": "notify", "route": "/notifications", "method": "POST"}
    assert sample(after, "api_http_requests_total", status_class="4xx", **labels) == 2
    assert sample(after, "api_http_request_duration_seconds_count", **labels) == 4
    logs = capsys.readouterr().err
    assert body["text"] not in logs
    events = [json.loads(line) for line in logs.splitlines()]
    done = [e for e in events if e["request_id"] == request_id and "status" in e]
    assert [e["level"] for e in done] == ["INFO", "WARNING", "ERROR", "ERROR"]
    assert all(e["service"] == "notify" and e["path"] == "/notifications" for e in done)
    assert done[1]["message_id"] == key
    assert done[2]["error_type"] == "user"


def test_reject_remote_metrics_even_with_local_forwarding_header():
    with TestClient(create_app(), client=("192.0.2.1", 35000)) as client:
        result = client.get("/metrics", headers={"X-Forwarded-For": "127.0.0.1"})
    assert result.status_code == 403
