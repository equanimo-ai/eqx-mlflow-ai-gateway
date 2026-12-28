"""
Fire-and-forget export of AI Gateway invocations to the Equanimo AI event pipeline.

Each successful gateway invocation becomes one canonical v2 event envelope
(``CanonicalEventEnvelope`` in ``@apc/shared``, ``sourceType: "ai-gateway"``). The post runs in a
background task: the gateway never waits for it, and any failure is logged and dropped.

DEMO ONLY: authentication is one static key shared with the pipeline, which files every event under
its configured demo tenant. Per-gateway API keys replace this.
"""

import asyncio
import hashlib
import itertools
import json
import logging
import socket
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import aiohttp
from fastapi import Request

from mlflow.environment_variables import (
    MLFLOW_EQX_AI_EVENTS_API_KEY,
    MLFLOW_EQX_AI_EVENTS_PATH,
    MLFLOW_EQX_AI_EVENTS_TIMEOUT_SECONDS,
    MLFLOW_EQX_AI_EVENTS_URL,
)

_logger = logging.getLogger(__name__)

CANONICAL_ENVELOPE_SCHEMA_VERSION = "2.0"
# MAX_ENVELOPE_BYTES in @apc/shared, which limits the whole JSON-encoded envelope.
MAX_ENVELOPE_BYTES = 256 * 1024
# The pipeline writes its own tenant id over the placeholder, which may be longer.
_ENVELOPE_HEADROOM_BYTES = 1024
_CUT_MARKER = "\n[... cut to fit ...]\n"
_BODY_READ_TIMEOUT_SECONDS = 5
_SHUTDOWN_GRACE_SECONDS = 2
# Events held while the pipeline is slow or down; beyond this new ones are dropped.
_MAX_PENDING_TASKS = 100
# The demo route replaces this with its own tenant.
_PLACEHOLDER_TENANT_ID = "t_demo"

# One session per server process, with `sequence` counting its events.
_SESSION_ID = str(uuid.uuid4())
_sequence = itertools.count()
_DEVICE_ID = f"mlflow-gateway:{socket.gethostname()}"

# Strong references to in-flight tasks: the event loop only keeps weak ones.
_pending_tasks: set[asyncio.Task[None]] = set()


def is_enabled() -> bool:
    return bool(MLFLOW_EQX_AI_EVENTS_URL.get() and MLFLOW_EQX_AI_EVENTS_API_KEY.get())


def _transport_of(url: str) -> str:
    scheme = urlparse(url).scheme.lower()
    return scheme if scheme in {"http", "https", "ws", "wss"} else "https"


def _encoded_size(envelope: dict[str, Any]) -> int:
    encoded = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
    return len(encoded.encode("utf-8"))


def _fit_to_limit(envelope: dict[str, Any]) -> dict[str, Any]:
    """
    Shorten the text, keeping its start and end, until the envelope fits. `payloadSizeBytes` and
    `payloadHash` still describe the whole body, which is how the pipeline knows it was cut.
    """
    limit = MAX_ENVELOPE_BYTES - _ENVELOPE_HEADROOM_BYTES
    text = envelope["event"]["rawPayload"]
    keep = len(text)
    while keep and (size := _encoded_size(envelope)) > limit:
        keep = int(keep * limit / size * 0.95)
        half = keep // 2
        envelope["event"]["rawPayload"] = text[:half] + _CUT_MARKER + text[len(text) - half :]
    return envelope


def build_gateway_event(
    *,
    body: dict[str, Any],
    target_url: str,
    http_method: str,
    is_streaming: bool,
    user_id: str | None,
    provider: str | None,
    endpoint_name: str | None,
    request_id: str | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    target_url = target_url.split("?", 1)[0]
    raw_payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    # A lone surrogate cannot be encoded; replace it so it cannot keep a request from being sent.
    payload_bytes = raw_payload.encode("utf-8", errors="replace")
    raw_payload = payload_bytes.decode("utf-8")
    event_id = str(uuid.uuid4())
    model = body.get("model") if isinstance(body.get("model"), str) else None
    timestamp = (now or datetime.now(timezone.utc)).isoformat(timespec="milliseconds")
    page_context = {
        "url": target_url,
        "domain": urlparse(target_url).hostname,
        "tool": provider,
        "model": model or endpoint_name,
    }
    envelope = {
        "schemaVersion": CANONICAL_ENVELOPE_SCHEMA_VERSION,
        "requestId": request_id or event_id,
        "type": "event",
        "event": {
            "eventId": event_id,
            "sessionId": _SESSION_ID,
            "sequence": next(_sequence),
            "tenantId": _PLACEHOLDER_TENANT_ID,
            "userId": user_id or "gateway",
            "deviceId": _DEVICE_ID,
            "eventType": "request",
            "eventTimestamp": timestamp.replace("+00:00", "Z"),
            "direction": "outbound",
            "sourceType": "ai-gateway",
            "wire": {
                "transport": _transport_of(target_url),
                "targetUrl": target_url,
                "httpMethod": http_method,
                "isStreaming": is_streaming,
            },
            "rawPayload": raw_payload,
            "payloadContentType": "application/json",
            "payloadHash": hashlib.sha256(payload_bytes).hexdigest(),
            "payloadSizeBytes": len(payload_bytes),
            "pageContext": {k: v for k, v in page_context.items() if v is not None},
        },
    }
    return _fit_to_limit(envelope)


class AiEventsClient:
    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        # A session is bound to the loop it was created on.
        loop = asyncio.get_running_loop()
        if self._session is None or self._session.closed or self._loop is not loop:
            self._loop = loop
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=MLFLOW_EQX_AI_EVENTS_TIMEOUT_SECONDS.get())
            )
        return self._session

    async def aclose(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def send(self, envelope: dict[str, Any]) -> None:
        url = MLFLOW_EQX_AI_EVENTS_URL.get().rstrip("/") + MLFLOW_EQX_AI_EVENTS_PATH.get()
        headers = {"X-Eqx-Api-Key": MLFLOW_EQX_AI_EVENTS_API_KEY.get()}
        # A redirect would carry the key to another host.
        async with self._get_session().post(
            url, json=envelope, headers=headers, allow_redirects=False
        ) as resp:
            if resp.status >= 300:
                _logger.warning(
                    "AI event pipeline rejected gateway event %s (HTTP %s)",
                    envelope["event"]["eventId"],
                    resp.status,
                )


_client = AiEventsClient()


async def _emit(
    request: Request,
    get_body: Callable[[Request], Awaitable[dict[str, Any]]],
    is_streaming: bool,
) -> None:
    try:
        body = await asyncio.wait_for(get_body(request), _BODY_READ_TIMEOUT_SECONDS)
        if not isinstance(body, dict):
            return
        state = request.state
        provider = getattr(state, "provider", None)

        envelope = build_gateway_event(
            body=body,
            target_url=str(request.url),
            http_method=request.method,
            is_streaming=is_streaming,
            user_id=getattr(state, "username", None),
            provider=str(provider) if provider else None,
            endpoint_name=request.path_params.get("endpoint_name"),
            request_id=request.headers.get("x-request-id"),
        )

        await _client.send(envelope)
    except Exception as e:
        # Never surfaces to the gateway caller: the event is dropped.
        _logger.warning("Failed to send gateway event to the AI event pipeline: %r", e)


def schedule_gateway_event(
    request: Request,
    *,
    get_body: Callable[[Request], Awaitable[dict[str, Any]]],
    is_streaming: bool,
) -> None:
    """Start sending the invocation's event in the background, if the export is configured."""
    if not is_enabled():
        return
    if len(_pending_tasks) >= _MAX_PENDING_TASKS:
        _logger.warning("AI event backlog is full; dropping a gateway event")
        return
    task = asyncio.create_task(_emit(request, get_body, is_streaming))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)


async def close_ai_events_client() -> None:
    """On server shutdown: give in-flight events a moment to go out, then close the session."""
    if _pending_tasks:
        await asyncio.wait(set(_pending_tasks), timeout=_SHUTDOWN_GRACE_SECONDS)
    await _client.aclose()
