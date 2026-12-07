from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from cybernet_voice.orchestrator_client import (
    ConverseEvent,
    OrchestratorClient,
    SSEParser,
    StateReporter,
    parse_event,
)

BASE = "http://orchestrator:8800"


def sse(*events: dict | str) -> bytes:
    lines = []
    for e in events:
        payload = e if isinstance(e, str) else json.dumps(e)
        lines.append(f"data: {payload}\n\n")
    return "".join(lines).encode()


async def collect(client: OrchestratorClient, text: str = "status?") -> list[ConverseEvent]:
    return [e async for e in client.converse(text, "sess-1")]


async def test_converse_streams_deltas_then_done() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        body = sse({"delta": "All systems "}, {"delta": "nominal."}, {"done": True, "reply": "All systems nominal."})
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    client = OrchestratorClient(BASE, "tok123", transport=httpx.MockTransport(handler))
    events = await collect(client)
    await client.aclose()

    assert seen["auth"] == "Bearer tok123"
    assert seen["body"] == {"text": "status?", "session_id": "sess-1", "source": "voice"}
    assert [e.kind for e in events] == ["delta", "delta", "done"]
    assert "".join(e.text for e in events if e.kind == "delta") == "All systems nominal."
    assert events[-1].text == "All systems nominal."


async def test_converse_error_event() -> None:
    transport = httpx.MockTransport(
        lambda r: httpx.Response(
            200,
            content=sse({"delta": "Hm"}, {"error": "spend cap reached"}),
            headers={"content-type": "text/event-stream"},
        )
    )
    client = OrchestratorClient(BASE, transport=transport)
    events = await collect(client)
    assert events[-1] == ConverseEvent("error", "spend cap reached")


async def test_converse_http_error_status() -> None:
    client = OrchestratorClient(BASE, transport=httpx.MockTransport(lambda r: httpx.Response(401, text="nope")))
    events = await collect(client)
    assert len(events) == 1 and events[0].kind == "error" and "401" in events[0].text


async def test_converse_connection_error() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = OrchestratorClient(BASE, transport=httpx.MockTransport(boom))
    events = await collect(client)
    assert events[0].kind == "error" and "ConnectError" in events[0].text


async def test_converse_json_fallback() -> None:
    client = OrchestratorClient(
        BASE, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"reply": "Done."}))
    )
    assert await collect(client) == [ConverseEvent("done", "Done.")]


async def test_converse_stream_without_terminal_event_still_finishes() -> None:
    transport = httpx.MockTransport(
        lambda r: httpx.Response(200, content=sse({"delta": "Partial"}), headers={"content-type": "text/event-stream"})
    )
    events = await collect(OrchestratorClient(BASE, transport=transport))
    assert [e.kind for e in events] == ["delta", "done"]


@respx.mock
async def test_stand_down_posts_contract_body() -> None:
    route = respx.post(f"{BASE}/api/killswitch/stand-down").mock(return_value=httpx.Response(200, json={"ok": True}))
    client = OrchestratorClient(BASE, "tok")
    assert await client.stand_down("Stand down!") is True
    sent = route.calls.last.request
    assert json.loads(sent.content) == {"source": "voice", "phrase": "Stand down!"}
    assert sent.headers["authorization"] == "Bearer tok"
    await client.aclose()


@respx.mock
async def test_stand_down_retries_on_server_error() -> None:
    route = respx.post(f"{BASE}/api/killswitch/stand-down").mock(side_effect=[httpx.Response(503), httpx.Response(200)])
    assert await OrchestratorClient(BASE).stand_down("stand down") is True
    assert route.call_count == 2


@respx.mock
async def test_post_state_is_best_effort() -> None:
    respx.post(f"{BASE}/api/voice/state").mock(side_effect=httpx.ConnectError("down"))
    assert await OrchestratorClient(BASE).post_state("thinking", text="hi") is False


@respx.mock
async def test_state_reporter_posts_in_order_and_dedupes() -> None:
    route = respx.post(f"{BASE}/api/voice/state").mock(return_value=httpx.Response(204))
    reporter = StateReporter(OrchestratorClient(BASE))
    reporter.start()
    reporter.report("listening")
    reporter.report("listening")  # duplicate, dropped
    reporter.report("thinking", text="status?")
    reporter.report("listening", heard="All systems")
    for _ in range(50):
        if route.call_count >= 3:
            break
        await asyncio.sleep(0.01)
    await reporter.stop()
    bodies = [json.loads(c.request.content) for c in route.calls]
    assert bodies == [
        {"state": "listening"},
        {"state": "thinking", "text": "status?"},
        {"state": "listening", "heard": "All systems"},
    ]


def test_state_reporter_disabled_never_queues() -> None:
    reporter = StateReporter(None)
    reporter.report("idle")  # must not raise without a loop or client
    assert reporter.current == "idle"


def test_sse_parser_handles_multiline_comments_and_crlf() -> None:
    p = SSEParser()
    out = [p.feed_line(line) for line in [": keepalive", "event: message", 'data: {"delta":', 'data: "x"}\r', ""]]
    assert out[-1] == '{"delta":\n"x"}'
    assert parse_event('{"delta": "x"}') == ConverseEvent("delta", "x")


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ('{"done": true, "reply": "ok"}', ConverseEvent("done", "ok")),
        ('{"error": "bad"}', ConverseEvent("error", "bad")),
        ("[DONE]", ConverseEvent("done")),
        ("plain text", ConverseEvent("delta", "plain text")),
        ('{"other": 1}', None),
    ],
)
def test_parse_event(payload: str, expected: ConverseEvent | None) -> None:
    assert parse_event(payload) == expected
