import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def test_probes_have_no_side_effects(tmp_path, monkeypatch):
    root = tmp_path / "var"
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(root))
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        assert not root.exists()
        body = {"message_id": str(uuid4()), "text": "test"}
        assert client.post("/notifications", json=body).status_code == 201
        registry = root / "processed_ids.json"
        before = registry.stat().st_mtime_ns, registry.read_bytes()
        assert client.get("/ready").status_code == 200
        assert (registry.stat().st_mtime_ns, registry.read_bytes()) == before
        assert len(list((root / "messages").iterdir())) == 1


@pytest.mark.parametrize("broken", ["messages", "processed_ids.json", ".write.lock"])
def test_storage_damage_is_detected_without_repair(tmp_path, monkeypatch, broken):
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(tmp_path))
    path = tmp_path / broken
    if broken == ".write.lock":
        path.mkdir()
    else:
        path.write_text("invalid", encoding="utf-8")
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        reply = client.get("/ready")
        assert reply.status_code == 503
        assert reply.json() == {"status": "not_ready", "reason": "storage_unavailable"}
    assert list(tmp_path.iterdir()) == [path]


def test_simulated_storage_outage(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NOTIFICATION_STORAGE_MODE", "unavailable")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    request_id = str(uuid4())
    body = {"message_id": str(uuid4()), "text": "synthetic input"}
    with TestClient(create_app(), client=("127.0.0.1", 35000)) as client:
        assert client.get("/health").status_code == 200
        ready = client.get("/ready")
        assert ready.status_code == 503
        assert ready.json()["reason"] == "storage_unavailable"
        result = client.post("/notifications", json=body, headers={"X-Request-ID": request_id})
        assert result.status_code == 503
        assert result.json() == {"detail": "storage_unavailable"}
        assert result.headers["X-Request-ID"] == request_id
        metrics = client.get("/metrics").text
        assert 'notification_requests_total{outcome="error"} 1.0' in metrics
        assert "notification_files_created_total 0.0" in metrics
        assert any(
            row.startswith("api_http_requests_total{") and 'route="/notifications"' in row
            and 'status_class="5xx"' in row and row.endswith(" 1.0")
            for row in metrics.splitlines()
        )
    assert not list(tmp_path.iterdir())
    logs = capsys.readouterr().err
    assert body["text"] not in logs and str(tmp_path) not in logs
    events = [json.loads(row) for row in logs.splitlines()]
    assert any(e.get("log_level") == "DEBUG" for e in events)
    [error] = [e for e in events if e["request_id"] == request_id and e["level"] == "ERROR"]
    assert error["error_type"] == "system"
    assert error["reason"] == "storage_unavailable"
