import json
import logging
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from ipaddress import ip_address
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest,
)


SERVICE = "notify"
METHODS = {"GET", "HEAD", "OPTIONS", "POST", "PUT", "DELETE", "PATCH"}
RESULTS = {201: "created", 200: "duplicate", 409: "conflict"}
REASONS = {
    409: "message_conflict",
    422: "invalid_input",
    503: "storage_unavailable",
}


def resolve_request_id(value: str | None) -> str:
    if value and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value):
        return value
    return str(uuid4())


def install_observability(api: FastAPI) -> tuple[Counter, Callable]:
    """Keep process-local series bounded and omit raw paths and request bodies."""
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError("Недопустимый LOG_LEVEL.")
    logger = logging.Logger(SERVICE, level=log_level)
    logger.addHandler(logging.StreamHandler())

    def emit(level: int, event: str, request_id: str, **fields):
        logger.log(level, json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": logging.getLevelName(level),
            "service": SERVICE,
            "event": event,
            "request_id": request_id,
            **fields,
        }))

    emit(logging.INFO, "service_started", str(uuid4()), log_level=log_level)
    registry = CollectorRegistry()
    http = Counter(
        "api_http_requests_total", "Completed HTTP requests.",
        ("service", "route", "method", "status_class"), registry=registry,
    )
    duration = Histogram(
        "api_http_request_duration_seconds", "HTTP request duration in seconds.",
        ("service", "route", "method"), registry=registry,
    )
    outcomes = Counter(
        "notification_requests_total", "Notification processing attempts.",
        ("outcome",), registry=registry,
    )
    for outcome in (*RESULTS.values(), "error"):
        outcomes.labels(outcome)
    files = Counter(
        "notification_files_created_total", "Published message files.", registry=registry,
    )

    @api.get("/metrics", include_in_schema=False)
    def metrics(request: Request):
        try:
            local = request.client and ip_address(request.client.host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise HTTPException(403, "Метрики доступны только локально.")
        return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})

    @api.middleware("http")
    async def observe(request: Request, call_next):
        started = perf_counter()
        incoming = request.headers.getlist("X-Request-ID")
        request_id = resolve_request_id(incoming[0] if len(incoming) == 1 else None)
        request.state.request_id = request_id
        method = request.method if request.method in METHODS else "OTHER"
        try:
            response = await call_next(request)
        except Exception:
            response = JSONResponse({"detail": "internal_error"}, status_code=500)
        response.headers["X-Request-ID"] = request_id
        status = response.status_code
        elapsed = perf_counter() - started
        route = getattr(request.scope.get("route"), "path", "unmatched")
        http.labels(SERVICE, route, method, f"{status // 100}xx").inc()
        duration.labels(SERVICE, route, method).observe(elapsed)
        fields = {}
        event = "request_finished"
        level = logging.INFO
        if route == "/notifications" and method == "POST":
            outcome = RESULTS.get(status, "error")
            outcomes.labels(outcome).inc()
            event = f"notification_{outcome}"
            if outcome == "duplicate":
                level = logging.WARNING
            if hasattr(request.state, "message_id"):
                fields["message_id"] = request.state.message_id
        if status >= 400:
            level = logging.ERROR
            fields["error_type"] = "user" if status < 500 else "system" if status == 503 else "program"
            fields["reason"] = REASONS.get(status, "http_error" if status < 500 else "internal_error")
        emit(level, event, request_id, method=method, path=route, status=status,
             duration_ms=round(elapsed * 1000, 3), **fields)
        return response

    return files, emit
