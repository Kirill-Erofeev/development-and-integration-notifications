import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.mark.parametrize("delay", ["-1", "inf", "nan", "wrong"])
def test_reject_invalid_delay(monkeypatch, delay):
    monkeypatch.setenv("NOTIFICATION_DELAY_SECONDS", delay)
    with pytest.raises(ValueError):
        create_app()


def test_delay_after_commit_and_retry_after_restart(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NOTIFICATION_DELAY_SECONDS", "5")
    key = str(uuid4())
    body = {"message_id": key, "text": "synthetic input"}
    message = tmp_path / "messages" / f"{key}.txt"
    registry = tmp_path / "processed_ids.json"
    waits = []

    async def capture_wait(seconds):
        assert message.read_text(encoding="utf-8") == body["text"]
        assert key in json.loads(registry.read_text(encoding="utf-8"))
        waits.append(seconds)

    monkeypatch.setattr("app.main.sleep", capture_wait)
    with TestClient(create_app()) as slow:
        assert slow.get("/ready").status_code == 200
        first = slow.post("/notifications", json=body, headers={"X-Request-ID": "slow-1"})
        assert first.status_code == 201
    assert waits == [5.0]
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    [delayed] = [e for e in events if e["event"] == "notification_response_delayed"]
    assert delayed["message_id"] == key and delayed["request_id"] == "slow-1"
    before = message.stat().st_mtime_ns, registry.stat().st_mtime_ns

    monkeypatch.setenv("NOTIFICATION_DELAY_SECONDS", "0")
    with TestClient(create_app()) as restored:
        result = restored.post("/notifications", json=body, headers={"X-Request-ID": "retry-1"})
        assert result.status_code == 200 and result.json()["status"] == "duplicate"
        assert result.headers["X-Request-ID"] == "retry-1"
    assert waits == [5.0]
    assert (message.stat().st_mtime_ns, registry.stat().st_mtime_ns) == before
    assert list(message.parent.iterdir()) == [message]
