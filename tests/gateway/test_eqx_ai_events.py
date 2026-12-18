import asyncio
import base64
import json
import re
import time
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import Request
from fastapi.responses import StreamingResponse

from mlflow.gateway import eqx_ai_events
from mlflow.gateway.eqx_ai_events import (
    MAX_RAW_PAYLOAD_BYTES,
    AiEventsClient,
    build_gateway_event,
    schedule_gateway_event,
)
from mlflow.server.gateway_api import GatewayInvocationType, _record_gateway_invocation

API_KEY = "test-api-key"
TENANT_ID = "t_acme"
CHAT_BODY = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello"}]}


def _session_jwt(tenant_id: str = TENANT_ID, exp: float | None = None) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    claims = {"tenant_id": tenant_id, "sub": "apikey:k1", "exp": exp or time.time() + 3600}
    return f"{b64({'alg': 'HS256'})}.{b64(claims)}.sig"


class FakePipeline:
    """Stands in for ai-event-pipeline: API key bootstrap plus the gateway stream route."""

    def __init__(self, *, bootstrap_status=200, event_status=200, hang_before_headers=False):
        self.bootstrap_status = bootstrap_status
        self.event_status = event_status
        self.hang_before_headers = hang_before_headers
        self.bootstrap_calls = 0
        self.events: list[tuple[dict[str, Any], dict[str, str]]] = []
        self.received = asyncio.Event()
        self.stream_finished = False

    async def bootstrap(self, request: web.Request) -> web.Response:
        self.bootstrap_calls += 1
        if request.headers.get("X-APC-Api-Key") != API_KEY or self.bootstrap_status != 200:
            return web.json_response({"error": "invalid"}, status=self.bootstrap_status or 401)
        return web.json_response({"jwt": _session_jwt(), "config": {"tenantId": TENANT_ID}})

    async def gateway_stream(self, request: web.Request) -> web.StreamResponse:
        self.events.append((await request.json(), dict(request.headers)))
        self.received.set()
        if self.hang_before_headers:
            await asyncio.sleep(30)
        if self.event_status != 200:
            return web.json_response({"error": "nope"}, status=self.event_status)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(b'event: init\ndata: {"status":"processing"}\n\n')
        # Classification and evaluation take a while; the sender must not wait for this.
        await asyncio.sleep(5)
        await resp.write(b'event: verdict\ndata: {"decision":"allow"}\n\n')
        self.stream_finished = True
        return resp


@pytest_asyncio.fixture
async def pipeline(monkeypatch):
    fake = FakePipeline()
    app = web.Application()
    app.router.add_get("/v1/bootstrap/api-key", fake.bootstrap)
    app.router.add_post("/v1/events/gateway/stream", fake.gateway_stream)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    monkeypatch.setenv("MLFLOW_EQX_AI_EVENTS_URL", str(server.make_url("")))
    monkeypatch.setenv("MLFLOW_EQX_AI_EVENTS_API_KEY", API_KEY)
    monkeypatch.setattr(eqx_ai_events, "_client", AiEventsClient())
    yield fake
    await eqx_ai_events.close_ai_events_client()
    await server.close()


def _make_request(
    body: dict[str, Any], path: str = "/gateway/my-endpoint/mlflow/invocations"
) -> Request:
    raw = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("localhost", 5001),
        "path": path,
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"x-request-id", b"req-123")],
        "path_params": {"endpoint_name": "my-endpoint"},
    }
    request = Request(scope, receive)
    request.state.username = "alice"
    request.state.provider = "openai"
    return request


async def _get_body(request: Request) -> dict[str, Any]:
    return await request.json()


async def _drain_pending_tasks():
    if eqx_ai_events._pending_tasks:
        await asyncio.gather(*eqx_ai_events._pending_tasks)


def test_build_gateway_event_matches_canonical_contract():
    envelope = build_gateway_event(
        tenant_id=TENANT_ID,
        body=CHAT_BODY,
        target_url="https://gw.example.com/gateway/my-endpoint/mlflow/invocations",
        http_method="POST",
        is_streaming=False,
        user_id="alice",
        provider="openai",
        endpoint_name="my-endpoint",
        request_id="req-123",
    )
    event = envelope["event"]

    # The checks isValidCanonicalEnvelope (@apc/shared eventEnvelope.ts) applies.
    assert envelope["schemaVersion"] == "2.0"
    assert envelope["type"] == "event"
    assert envelope["requestId"] == "req-123"
    assert re.fullmatch(r"[0-9A-Za-z_-]{20,64}", event["eventId"])
    assert event["sessionId"]
    assert isinstance(event["sequence"], int)
    assert event["sequence"] >= 0
    assert re.fullmatch(r"t_[a-z0-9_]+", event["tenantId"])
    assert event["userId"] == "alice"
    assert event["deviceId"].startswith("mlflow-gateway:")
    assert event["eventType"] == "request"
    assert event["eventTimestamp"].endswith("Z")
    assert event["direction"] == "outbound"
    assert event["sourceType"] == "gateway"

    assert json.loads(event["rawPayload"]) == CHAT_BODY
    assert event["payloadSizeBytes"] == len(event["rawPayload"].encode())
    assert re.fullmatch(r"[0-9a-f]{64}", event["payloadHash"])
    assert event["wire"] == {
        "transport": "https",
        "targetUrl": "https://gw.example.com/gateway/my-endpoint/mlflow/invocations",
        "httpMethod": "POST",
        "isStreaming": False,
    }
    assert event["pageContext"] == {
        "url": "https://gw.example.com/gateway/my-endpoint/mlflow/invocations",
        "domain": "gw.example.com",
        "tool": "openai",
        "model": "gpt-4o",
    }


def test_build_gateway_event_defaults_and_large_body():
    body = {"input": "x" * (MAX_RAW_PAYLOAD_BYTES + 1)}
    event = build_gateway_event(
        tenant_id=TENANT_ID,
        body=body,
        target_url="http://localhost:5001/gateway/emb/mlflow/invocations",
        http_method="POST",
        is_streaming=True,
        user_id=None,
        provider=None,
        endpoint_name="emb",
        request_id=None,
    )
    assert event["requestId"] == event["event"]["eventId"]
    assert event["event"]["userId"] == "gateway"
    assert "rawPayload" not in event["event"]
    assert event["event"]["payloadSizeBytes"] > MAX_RAW_PAYLOAD_BYTES
    assert event["event"]["pageContext"]["model"] == "emb"
    assert "tool" not in event["event"]["pageContext"]
    assert event["event"]["wire"]["transport"] == "http"


def test_sequence_increases():
    kwargs = {
        "tenant_id": TENANT_ID,
        "body": CHAT_BODY,
        "target_url": "http://localhost/x",
        "http_method": "POST",
        "is_streaming": False,
        "user_id": None,
        "provider": None,
        "endpoint_name": None,
        "request_id": None,
    }
    first = build_gateway_event(**kwargs)["event"]
    second = build_gateway_event(**kwargs)["event"]
    assert second["sequence"] == first["sequence"] + 1
    assert second["sessionId"] == first["sessionId"]


@pytest.mark.asyncio
async def test_disabled_without_config(monkeypatch):
    monkeypatch.delenv("MLFLOW_EQX_AI_EVENTS_URL", raising=False)
    monkeypatch.delenv("MLFLOW_EQX_AI_EVENTS_API_KEY", raising=False)
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    assert not eqx_ai_events._pending_tasks


@pytest.mark.asyncio
async def test_sends_event_without_waiting_for_verdict(pipeline):
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)

    start = time.perf_counter()
    await asyncio.wait_for(_drain_pending_tasks(), timeout=3)
    assert time.perf_counter() - start < 3
    assert not pipeline.stream_finished

    [(envelope, headers)] = pipeline.events
    scheme, token = headers["Authorization"].split(" ")
    assert scheme == "Bearer"
    assert eqx_ai_events._jwt_claims(token)["tenant_id"] == TENANT_ID
    assert headers["Accept"] == "text/event-stream"
    event = envelope["event"]
    assert event["tenantId"] == TENANT_ID
    assert event["userId"] == "alice"
    assert event["pageContext"]["tool"] == "openai"
    assert (
        event["wire"]["targetUrl"] == "http://localhost:5001/gateway/my-endpoint/mlflow/invocations"
    )
    assert json.loads(event["rawPayload"]) == CHAT_BODY
    assert envelope["requestId"] == "req-123"


@pytest.mark.asyncio
async def test_session_token_is_cached(pipeline):
    for _ in range(3):
        schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    await asyncio.wait_for(_drain_pending_tasks(), timeout=5)
    assert len(pipeline.events) == 3
    assert pipeline.bootstrap_calls == 1


@pytest.mark.asyncio
async def test_unauthorized_event_drops_cached_token(pipeline):
    pipeline.event_status = 401
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    await asyncio.wait_for(_drain_pending_tasks(), timeout=3)

    pipeline.event_status = 200
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    await asyncio.wait_for(_drain_pending_tasks(), timeout=3)
    assert pipeline.bootstrap_calls == 2
    assert len(pipeline.events) == 2


@pytest.mark.asyncio
async def test_rejected_api_key_sends_nothing(pipeline, monkeypatch):
    monkeypatch.setenv("MLFLOW_EQX_AI_EVENTS_API_KEY", "wrong-key")
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    await asyncio.wait_for(_drain_pending_tasks(), timeout=3)
    assert pipeline.bootstrap_calls == 1
    assert pipeline.events == []


@pytest.mark.asyncio
async def test_unreachable_pipeline_is_swallowed(monkeypatch):
    monkeypatch.setenv("MLFLOW_EQX_AI_EVENTS_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("MLFLOW_EQX_AI_EVENTS_API_KEY", API_KEY)
    monkeypatch.setattr(eqx_ai_events, "_client", AiEventsClient())
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    await asyncio.wait_for(_drain_pending_tasks(), timeout=5)
    await eqx_ai_events.close_ai_events_client()


@pytest.mark.asyncio
async def test_decorated_route_does_not_wait_for_pipeline(pipeline):
    pipeline.hang_before_headers = True

    @_record_gateway_invocation(GatewayInvocationType.MLFLOW_INVOCATIONS)
    async def handler(endpoint_name: str, request: Request):
        await request.json()
        return {"ok": True}

    start = time.perf_counter()
    result = await handler("my-endpoint", _make_request(CHAT_BODY))
    assert result == {"ok": True}
    assert time.perf_counter() - start < 1

    await asyncio.wait_for(pipeline.received.wait(), timeout=3)
    [(envelope, _)] = pipeline.events
    assert envelope["event"]["wire"]["isStreaming"] is False
    for task in list(eqx_ai_events._pending_tasks):
        task.cancel()


@pytest.mark.asyncio
async def test_decorated_streaming_route_is_marked_streaming(pipeline):
    @_record_gateway_invocation(GatewayInvocationType.MLFLOW_INVOCATIONS)
    async def handler(endpoint_name: str, request: Request):
        await request.json()

        async def chunks():
            yield b"data: {}\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    await handler("my-endpoint", _make_request({**CHAT_BODY, "stream": True}))
    await asyncio.wait_for(_drain_pending_tasks(), timeout=3)
    [(envelope, _)] = pipeline.events
    assert envelope["event"]["wire"]["isStreaming"] is True


@pytest.mark.asyncio
async def test_failed_invocation_sends_no_event(pipeline):
    @_record_gateway_invocation(GatewayInvocationType.MLFLOW_INVOCATIONS)
    async def handler(endpoint_name: str, request: Request):
        await request.json()
        raise ValueError("provider down")

    with pytest.raises(ValueError, match="provider down"):
        await handler("my-endpoint", _make_request(CHAT_BODY))
    assert not eqx_ai_events._pending_tasks
    assert pipeline.events == []


@pytest.mark.asyncio
async def test_close_flushes_pending_events_and_closes_session(pipeline):
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    await eqx_ai_events.close_ai_events_client()
    assert len(pipeline.events) == 1
    assert eqx_ai_events._client._session is None
