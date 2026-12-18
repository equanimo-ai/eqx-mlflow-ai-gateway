"""
Fire-and-forget export of AI Gateway invocations to the Equanimo AI event pipeline.

Each successful gateway invocation becomes one canonical v2 event envelope
(``CanonicalEventEnvelope`` in ``@apc/shared``, ``sourceType: "gateway"``) posted to the
pipeline's gateway stream route. The post runs in a background task: the gateway never waits for
it, and any failure is logged and dropped. The pipeline answers with an SSE stream (classification
and policy evaluation); only the status line is read, and the pipeline finishes its work even after
the connection closes.

Authentication uses a tenant API key exchanged at ``/v1/bootstrap/api-key`` for an HS256 session
token, which is cached until shortly before it expires. The token's ``tenant_id`` claim is the
envelope's ``tenantId``, since the pipeline rejects an envelope whose tenant differs from the
token's.
"""

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import socket
import time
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
BOOTSTRAP_API_KEY_PATH = "/v1/bootstrap/api-key"
# MAX_ENVELOPE_BYTES in @apc/shared: a larger body is described (hash, size) but not shipped.
MAX_RAW_PAYLOAD_BYTES = 256 * 1024
# Refresh the session token this long before it expires.
_TOKEN_REFRESH_MARGIN_SECONDS = 60
# Used when the session token carries no readable `exp`.
_DEFAULT_TOKEN_TTL_SECONDS = 300
_BODY_READ_TIMEOUT_SECONDS = 5
_SHUTDOWN_GRACE_SECONDS = 2

# One session per server process, with `sequence` counting its events.
_SESSION_ID = str(uuid.uuid4())
_sequence = itertools.count()
_DEVICE_ID = f"mlflow-gateway:{socket.gethostname()}"

# Strong references to in-flight tasks: the event loop only keeps weak ones.
_pending_tasks: set[asyncio.Task[None]] = set()


def is_enabled() -> bool:
    return bool(MLFLOW_EQX_AI_EVENTS_URL.get() and MLFLOW_EQX_AI_EVENTS_API_KEY.get())


def _jwt_claims(token: str) -> dict[str, Any]:
    # Read-only peek at our own session token's claims; the pipeline verifies it.
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def _transport_of(url: str) -> str:
    scheme = urlparse(url).scheme.lower()
    return scheme if scheme in {"http", "https", "ws", "wss"} else "https"


def build_gateway_event(
    *,
    tenant_id: str,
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
    raw_payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    payload_bytes = raw_payload.encode("utf-8")
    event_id = str(uuid.uuid4())
    model = body.get("model") if isinstance(body.get("model"), str) else None
    timestamp = (now or datetime.now(timezone.utc)).isoformat(timespec="milliseconds")
    page_context = {
        "url": target_url,
        "domain": urlparse(target_url).hostname,
        "tool": provider,
        "model": model or endpoint_name,
    }
    return {
        "schemaVersion": CANONICAL_ENVELOPE_SCHEMA_VERSION,
        "requestId": request_id or event_id,
        "type": "event",
        "event": {
            "eventId": event_id,
            "sessionId": _SESSION_ID,
            "sequence": next(_sequence),
            "tenantId": tenant_id,
            "userId": user_id or "gateway",
            "deviceId": _DEVICE_ID,
            "eventType": "request",
            "eventTimestamp": timestamp.replace("+00:00", "Z"),
            "direction": "outbound",
            "sourceType": "gateway",
            "wire": {
                "transport": _transport_of(target_url),
                "targetUrl": target_url,
                "httpMethod": http_method,
                "isStreaming": is_streaming,
            },
            **({"rawPayload": raw_payload} if len(payload_bytes) <= MAX_RAW_PAYLOAD_BYTES else {}),
            "payloadContentType": "application/json",
            "payloadHash": hashlib.sha256(payload_bytes).hexdigest(),
            "payloadSizeBytes": len(payload_bytes),
            "pageContext": {k: v for k, v in page_context.items() if v is not None},
        },
    }


class AiEventsClient:
    def __init__(self) -> None:
        self._token: str | None = None
        self._tenant_id: str | None = None
        self._token_expires_at = 0.0
        self._token_lock: asyncio.Lock | None = None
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
            self._token_lock = asyncio.Lock()
        return self._session

    async def aclose(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def invalidate_token(self) -> None:
        self._token = None
        self._token_expires_at = 0.0

    async def _get_credentials(self, session: aiohttp.ClientSession) -> tuple[str, str] | None:
        async with self._token_lock:
            if self._token and self._tenant_id and time.time() < self._token_expires_at:
                return self._token, self._tenant_id
            url = MLFLOW_EQX_AI_EVENTS_URL.get().rstrip("/") + BOOTSTRAP_API_KEY_PATH
            async with session.get(
                url, headers={"X-APC-Api-Key": MLFLOW_EQX_AI_EVENTS_API_KEY.get()}
            ) as resp:
                if resp.status != 200:
                    _logger.warning(
                        "AI event pipeline rejected the API key bootstrap (HTTP %s); "
                        "gateway events are not being sent",
                        resp.status,
                    )
                    return None
                data = await resp.json()
            token = data.get("jwt")
            if not isinstance(token, str) or not token:
                _logger.warning("AI event pipeline bootstrap returned no session token")
                return None
            claims = _jwt_claims(token)
            tenant_id = claims.get("tenant_id") or (data.get("config") or {}).get("tenantId")
            if not isinstance(tenant_id, str) or not tenant_id:
                _logger.warning("AI event pipeline session token carries no tenant id")
                return None
            exp = claims.get("exp")
            expires_at = (
                float(exp)
                if isinstance(exp, (int, float))
                else time.time() + _DEFAULT_TOKEN_TTL_SECONDS
            )
            self._token = token
            self._tenant_id = tenant_id
            self._token_expires_at = expires_at - _TOKEN_REFRESH_MARGIN_SECONDS
            return token, tenant_id

    async def send(self, build_envelope: Callable[[str], dict[str, Any]]) -> None:
        session = self._get_session()
        credentials = await self._get_credentials(session)
        if credentials is None:
            return
        token, tenant_id = credentials
        envelope = build_envelope(tenant_id)
        url = MLFLOW_EQX_AI_EVENTS_URL.get().rstrip("/") + MLFLOW_EQX_AI_EVENTS_PATH.get()
        # Leaving the context after the status line closes the connection without reading the
        # SSE stream: this is the "don't wait for the response" part.
        async with session.post(
            url,
            json=envelope,
            headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
        ) as resp:
            if resp.status == 401:
                self.invalidate_token()
            if resp.status >= 400:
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

        def build(tenant_id: str) -> dict[str, Any]:
            return build_gateway_event(
                tenant_id=tenant_id,
                body=body,
                target_url=str(request.url),
                http_method=request.method,
                is_streaming=is_streaming,
                user_id=getattr(state, "username", None),
                provider=str(provider) if provider else None,
                endpoint_name=request.path_params.get("endpoint_name"),
                request_id=request.headers.get("x-request-id"),
            )

        await _client.send(build)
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
    task = asyncio.create_task(_emit(request, get_body, is_streaming))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)


async def close_ai_events_client() -> None:
    """On server shutdown: give in-flight events a moment to go out, then close the session."""
    if _pending_tasks:
        await asyncio.wait(set(_pending_tasks), timeout=_SHUTDOWN_GRACE_SECONDS)
    await _client.aclose()
