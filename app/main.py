import logging
import math
import os
from asyncio import sleep
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, field_validator

from app.observability import install_observability
from app.storage import Conflict, Storage


class Notification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: UUID
    text: str

    @field_validator("message_id", mode="before")
    @classmethod
    def canonical_id(cls, value):
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError("Требуется UUID в канонической записи")
        return value

    @field_validator("text")
    @classmethod
    def nonempty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Текст сообщения не может быть пустым")
        return value


def create_app() -> FastAPI:
    api = FastAPI(title="Сервис уведомлений")
    mode = os.getenv("NOTIFICATION_STORAGE_MODE", "normal")
    if mode not in {"normal", "unavailable"}:
        raise ValueError("NOTIFICATION_STORAGE_MODE должен быть normal или unavailable.")
    delay = float(os.getenv("NOTIFICATION_DELAY_SECONDS", "0"))
    if not math.isfinite(delay) or delay < 0:
        raise ValueError("NOTIFICATION_DELAY_SECONDS должен быть конечным неотрицательным числом.")
    files, emit = install_observability(api)
    storage = Storage(Path(os.getenv("NOTIFICATION_DATA_DIR", "var")), files.inc)

    @api.get("/health")
    def health():
        return {"status": "ok"}

    @api.get("/ready")
    def ready():
        if mode == "unavailable" or not storage.available():
            return JSONResponse(
                {"status": "not_ready", "reason": "storage_unavailable"}, status_code=503,
            )
        return {"status": "ready"}

    @api.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        return JSONResponse(
            {"detail": "Укажите только message_id в формате UUID и непустой text."},
            status_code=422,
        )

    @api.post("/notifications", status_code=201, responses={200: {}, 409: {}, 503: {}})
    async def notify(data: Notification, request: Request, response: Response):
        request.state.message_id = str(data.message_id)
        emit(logging.INFO, "notification_received", request.state.request_id,
             message_id=request.state.message_id)
        if mode == "unavailable":
            raise HTTPException(503, "storage_unavailable")
        try:
            outcome = await run_in_threadpool(storage.save, data.message_id, data.text)
        except Conflict:
            raise HTTPException(409, "Для этого message_id уже сохранён другой текст.") from None
        except (OSError, UnicodeError):
            raise HTTPException(503, "storage_unavailable") from None
        if delay:
            # The client may time out after the file and registry are already committed.
            emit(logging.INFO, "notification_response_delayed", request.state.request_id,
                 message_id=request.state.message_id, outcome=outcome, delay_seconds=delay)
            await sleep(delay)
        if outcome == "duplicate":
            response.status_code = 200
        return {
            "status": outcome,
            "filename": f"{data.message_id}.txt",
            "message_id": str(data.message_id),
        }

    return api


app = create_app()
