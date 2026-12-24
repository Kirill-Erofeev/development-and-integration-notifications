import json
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import storage
from app.main import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(tmp_path))
    with TestClient(create_app()) as session:
        yield session


@pytest.fixture
def body():
    return {"message_id": str(uuid4()), "text": "Результат готов.\nВторая строка"}


def test_created_duplicate_conflict_and_restart(client, body, tmp_path):
    key = body["message_id"]
    path = tmp_path / "messages" / f"{key}.txt"
    first = client.post("/notifications", json=body)
    assert first.status_code == 201
    assert first.json() == {"status": "created", "filename": path.name, "message_id": key}
    assert path.read_bytes() == body["text"].encode("utf-8")
    registry = tmp_path / "processed_ids.json"
    entries = json.loads(registry.read_text(encoding="utf-8"))
    assert set(entries) == {key}
    with TestClient(create_app()) as restarted:
        duplicate = restarted.post("/notifications", json=body)
        assert duplicate.status_code == 200
        assert duplicate.json() == {**first.json(), "status": "duplicate"}
        conflict = restarted.post("/notifications", json={**body, "text": "Другой текст"})
        assert conflict.status_code == 409
    assert list(path.parent.iterdir()) == [path]
    assert path.read_bytes() == body["text"].encode("utf-8")
    assert json.loads(registry.read_text(encoding="utf-8")) == entries


@pytest.mark.parametrize("changes", [
    {"message_id": "../path"}, {"message_id": uuid4().hex},
    {"message_id": "ABCDEF00-0000-4000-8000-000000000000"},
    {"message_id": 42}, {"text": "  "}, {"text": 1}, {"unknown": "field"},
])
def test_reject_bad_payload_before_storage(client, body, tmp_path, changes):
    result = client.post("/notifications", json={**body, **changes})
    assert result.status_code == 422
    assert not list(tmp_path.iterdir())


def test_concurrent_requests(client, tmp_path, body):
    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(
            lambda _: client.post("/notifications", json=body).status_code, range(12)
        ))
    assert sorted(codes) == [200] * 11 + [201]
    assert len(list((tmp_path / "messages").iterdir())) == 1


def test_recover_after_interrupted_registry_write(tmp_path, body, monkeypatch):
    store = storage.Storage(tmp_path)
    key = UUID(body["message_id"])
    publish = storage._publish

    def fail_registry(path, payload):
        if path == store.registry:
            raise OSError
        publish(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_publish", fail_registry)
        with pytest.raises(OSError):
            store.save(key, body["text"])
    with pytest.raises(storage.Conflict):
        store.save(key, "Другой текст")
    assert store.save(key, body["text"]) == "duplicate"
    assert set(json.loads(store.registry.read_text(encoding="utf-8"))) == {str(key)}
    assert len(list(store.messages.iterdir())) == 1
