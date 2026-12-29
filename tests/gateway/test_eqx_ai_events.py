import asyncio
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
    MAX_ENVELOPE_BYTES,
    AiEventsClient,
    build_gateway_event,
    schedule_gateway_event,
)
from mlflow.server.gateway_api import (
    GatewayInvocationType,
    _get_request_body,
    _record_gateway_invocation,
)

API_KEY = "0f8b6c1e-5d2a-4f7b-9c3e-1a2b3c4d5e6f"
CHAT_BODY = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello"}]}


class FakePipeline:
    """Stands in for ai-event-pipeline's demo ingest route."""

    def __init__(self):
        self.status = 202
        self.hang = False
        self.events: list[dict[str, Any]] = []
        self.api_keys: list[str | None] = []
        self.received = asyncio.Event()

    async def ingest(self, request: web.Request) -> web.Response:
        self.api_keys.append(request.headers.get("X-Eqx-Api-Key"))
        self.events.append(await request.json())
        self.received.set()
        if self.hang:
            await asyncio.sleep(30)
        return web.json_response({}, status=self.status)


@pytest_asyncio.fixture
async def pipeline(monkeypatch):
    fake = FakePipeline()
    app = web.Application()
    app.router.add_post("/v1/demo/ai-gateway/events", fake.ingest)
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
    assert event["sourceType"] == "ai-gateway"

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
    body = {"input": "x" * (MAX_ENVELOPE_BYTES + 1)}
    event = build_gateway_event(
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
    assert event["event"]["payloadSizeBytes"] > MAX_ENVELOPE_BYTES
    assert event["event"]["pageContext"]["model"] == "emb"
    assert "tool" not in event["event"]["pageContext"]
    assert event["event"]["wire"]["transport"] == "http"


@pytest.mark.parametrize(
    "content",
    [
        "x" * 500_000,
        '"\\\n' * 100_000,
        "\u65e5" * 200_000,
        "\x01" * 200_000,
    ],
    ids=["plain", "escapes", "multibyte", "control"],
)
def test_large_body_is_cut_to_fit_keeping_both_ends(content):
    body = {"input": f"START{content}END"}
    envelope = build_gateway_event(
        body=body,
        target_url="http://localhost/x",
        http_method="POST",
        is_streaming=False,
        user_id=None,
        provider=None,
        endpoint_name=None,
        request_id=None,
    )
    event = envelope["event"]
    encoded = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode()
    assert MAX_ENVELOPE_BYTES // 2 < len(encoded) <= MAX_ENVELOPE_BYTES - 1024
    assert "START" in event["rawPayload"]
    assert "END" in event["rawPayload"]
    assert len(event["rawPayload"].encode()) < event["payloadSizeBytes"]


def test_lone_surrogate_does_not_stop_the_event():
    envelope = build_gateway_event(
        body={"input": "a\ud800b"},
        target_url="http://localhost/x",
        http_method="POST",
        is_streaming=False,
        user_id=None,
        provider=None,
        endpoint_name=None,
        request_id=None,
    )
    assert envelope["event"]["rawPayload"] == '{"input":"a?b"}'


def test_sequence_increases():
    kwargs = {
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
async def test_sends_event(pipeline):
    schedule_gateway_event(_make_request(CHAT_BODY), get_body=_get_body, is_streaming=False)
    await asyncio.wait_for(_drain_pending_tasks(), timeout=3)

    [envelope] = pipeline.events
    assert pipeline.api_keys == [API_KEY]
    assert envelope["event"]["userId"] == "alice"
    assert envelope["event"]["sourceType"] == "ai-gateway"
    assert json.loads(envelope["event"]["rawPayload"]) == CHAT_BODY
    assert envelope["requestId"] == "req-123"


@pytest.mark.asyncio
async def test_model_popped_by_the_handler_is_still_sent_and_query_is_not(pipeline):
    @_record_gateway_invocation(GatewayInvocationType.OPENAI_PASSTHROUGH_CHAT)
    async def handler(request: Request):
        (await _get_request_body(request)).pop("model")
        return {}

    request = _make_request(CHAT_BODY)
    request.scope["query_string"] = b"key=SECRET"
    await handler(request)
    await asyncio.wait_for(_drain_pending_tasks(), timeout=3)
    [envelope] = pipeline.events
    assert json.loads(envelope["event"]["rawPayload"]) == CHAT_BODY
    assert "SECRET" not in json.dumps(envelope)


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
    pipeline.hang = True

    @_record_gateway_invocation(GatewayInvocationType.MLFLOW_INVOCATIONS)
    async def handler(endpoint_name: str, request: Request):
        await request.json()
        return {"ok": True}

    start = time.perf_counter()
    result = await handler("my-endpoint", _make_request(CHAT_BODY))
    assert result == {"ok": True}
    assert time.perf_counter() - start < 1

    await asyncio.wait_for(pipeline.received.wait(), timeout=3)
    [envelope] = pipeline.events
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
    [envelope] = pipeline.events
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
