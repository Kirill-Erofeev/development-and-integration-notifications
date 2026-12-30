from hashlib import sha256
import json
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app


def test_rejected_and_retried_messages_preserve_original(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFICATION_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NOTIFICATION_STORAGE_MODE", "normal")
    monkeypatch.setenv("NOTIFICATION_DELAY_SECONDS", "0")
    key = str(uuid4())
    prediction = "Прогноз Iris — gamma."
    message = tmp_path / "messages" / f"{key}.txt"
    registry = tmp_path / "processed_ids.json"

    with TestClient(create_app()) as client:
        def submit(text, code):
            trace = str(uuid4())
            response = client.post("/notifications", headers={"X-Request-ID": trace},
                                   json={"message_id": key, "text": text})
            assert response.status_code == code
            assert response.headers["X-Request-ID"] == trace
            return response.json()

        submit(" \t\n", 422)
        assert not list(tmp_path.iterdir())
        receipt = {"message_id": key, "filename": message.name}
        assert submit(prediction, 201) == {**receipt, "status": "created"}
        original = prediction.encode("utf-8")
        recorded = registry.read_bytes()
        assert json.loads(recorded) == {key: sha256(original).hexdigest()}

        def check_storage():
            assert list(message.parent.iterdir()) == [message]
            assert message.read_bytes() == original
            assert registry.read_bytes() == recorded

        check_storage()
        submit(prediction + " ", 409)
        check_storage()
        assert submit(prediction, 200) == {**receipt, "status": "duplicate"}
        check_storage()
