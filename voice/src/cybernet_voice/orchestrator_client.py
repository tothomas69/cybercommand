"""HTTP client for the orchestrator (the only "brain" the voice service talks to).

Contract (base URL = ORCHESTRATOR_URL, header ``Authorization: Bearer
${VOICE_SERVICE_TOKEN}``):

* ``POST /api/chief/converse`` ``{"text", "session_id", "source": "voice"}``
  -> ``text/event-stream`` of ``data: {"delta": ...}`` ... then
  ``data: {"done": true, "reply": ...}``; errors as ``data: {"error": ...}``.
* ``POST /api/killswitch/stand-down`` ``{"source": "voice", "phrase"}``.
* ``POST /api/voice/state`` ``{"state", "text"?, "heard"?}`` (best effort).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from loguru import logger

VoiceState = Literal["idle", "listening", "thinking", "speaking"]


@dataclass(frozen=True)
class ConverseEvent:
    kind: Literal["delta", "done", "error"]
    text: str = ""


class SSEParser:
    """Minimal server-sent-events parser: feed lines, get ``data`` payloads."""

    def __init__(self) -> None:
        self._data: list[str] = []

    def feed_line(self, line: str) -> str | None:
        line = line.rstrip("\r")
        if line == "":
            if not self._data:
                return None
            payload = "\n".join(self._data)
            self._data = []
            return payload
        if line.startswith(":"):
            return None  # comment / keep-alive
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        return None

    def flush(self) -> str | None:
        return self.feed_line("")


def parse_event(payload: str) -> ConverseEvent | None:
    """Turn one SSE ``data`` payload into a ConverseEvent (None = ignore)."""
    if payload.strip() == "[DONE]":
        return ConverseEvent("done")
    try:
        obj: Any = json.loads(payload)
    except json.JSONDecodeError:
        # Tolerate a plain-text delta.
        return ConverseEvent("delta", payload)
    if not isinstance(obj, dict):
        return None
    if obj.get("error"):
        return ConverseEvent("error", str(obj["error"]))
    if obj.get("done"):
        return ConverseEvent("done", str(obj.get("reply") or ""))
    if "delta" in obj:
        return ConverseEvent("delta", str(obj["delta"] or ""))
    return None


class OrchestratorClient:
    def __init__(
        self,
        base_url: str,
        token: str = "",
        *,
        converse_timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {"User-Agent": "cybernet-voice/0.1"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._converse_timeout = converse_timeout
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(10.0, connect=5.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def converse(self, text: str, session_id: str) -> AsyncIterator[ConverseEvent]:
        """Stream the Chief's reply. Always ends with a ``done`` or ``error`` event."""
        body = {"text": text, "session_id": session_id, "source": "voice"}
        timeout = httpx.Timeout(self._converse_timeout, connect=5.0)
        try:
            async with self._http.stream(
                "POST",
                "/api/chief/converse",
                json=body,
                headers={"Accept": "text/event-stream"},
                timeout=timeout,
            ) as resp:
                if resp.status_code != 200:
                    detail = (await resp.aread()).decode(errors="replace")[:200]
                    yield ConverseEvent("error", f"HTTP {resp.status_code}: {detail}")
                    return
                ctype = resp.headers.get("content-type", "")
                if "application/json" in ctype:
                    # Non-streaming fallback: {"reply": "..."}.
                    data = json.loads(await resp.aread())
                    if isinstance(data, dict) and data.get("error"):
                        yield ConverseEvent("error", str(data["error"]))
                    else:
                        reply = data.get("reply", "") if isinstance(data, dict) else str(data)
                        yield ConverseEvent("done", str(reply))
                    return

                parser = SSEParser()
                async for line in resp.aiter_lines():
                    payload = parser.feed_line(line)
                    if payload is None:
                        continue
                    event = parse_event(payload)
                    if event is None:
                        continue
                    yield event
                    if event.kind in ("done", "error"):
                        return
                tail = parser.flush()
                if tail is not None and (event := parse_event(tail)) is not None:
                    yield event
                    if event.kind in ("done", "error"):
                        return
                # Stream closed without a terminal event: treat what we got as complete.
                yield ConverseEvent("done", "")
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            yield ConverseEvent("error", f"{type(exc).__name__}: {exc}")

    async def voice_settings(self) -> dict[str, Any] | None:
        """The voice chosen in the Cybernet console, or None if unreachable."""
        try:
            r = await self._http.get("/api/voice/settings")
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001 - keep the local default voice
            logger.warning(f"Could not read voice settings from orchestrator: {exc}")
            return None

    async def stand_down(self, phrase: str, *, attempts: int = 2) -> bool:
        body = {"source": "voice", "phrase": phrase}
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._http.post(
                    "/api/killswitch/stand-down", json=body, timeout=httpx.Timeout(5.0, connect=3.0)
                )
                if resp.is_success:
                    return True
                logger.error(f"Stand-down rejected: HTTP {resp.status_code} {resp.text[:200]}")
                if resp.status_code < 500:
                    return False
            except httpx.HTTPError as exc:
                logger.error(f"Stand-down attempt {attempt} failed: {exc}")
        return False

    async def post_state(self, state: VoiceState, *, text: str | None = None, heard: str | None = None) -> bool:
        body: dict[str, Any] = {"state": state}
        if text is not None:
            body["text"] = text
        if heard is not None:
            body["heard"] = heard
        try:
            resp = await self._http.post("/api/voice/state", json=body, timeout=httpx.Timeout(2.0, connect=1.0))
            return resp.is_success
        except httpx.HTTPError as exc:
            logger.debug(f"voice/state post failed (ignored): {exc}")
            return False


class StateReporter:
    """Fire-and-forget, ordered, de-duplicated voice state reporting.

    ``report()`` never blocks and never raises; a background task posts the
    queued states in order. If the queue fills (orchestrator down), new
    states are dropped.
    """

    def __init__(self, client: OrchestratorClient | None, *, enabled: bool = True, maxsize: int = 32):
        self._client = client
        self._enabled = enabled and client is not None
        self._queue: asyncio.Queue[tuple[VoiceState, str | None, str | None]] = asyncio.Queue(maxsize)
        self._task: asyncio.Task[None] | None = None
        self._last: tuple[VoiceState, str | None, str | None] | None = None
        self.current: VoiceState = "idle"

    def start(self) -> None:
        if self._enabled and self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run(), name="voice-state")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def report(self, state: VoiceState, *, text: str | None = None, heard: str | None = None) -> None:
        self.current = state
        item = (state, text, heard)
        if not self._enabled or item == self._last:
            return
        self._last = item
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            logger.debug("voice/state queue full; dropping state update")

    async def _run(self) -> None:
        assert self._client is not None
        while True:
            state, text, heard = await self._queue.get()
            try:
                await self._client.post_state(state, text=text, heard=heard)
            except Exception as exc:  # belt and braces: never let this task die
                logger.debug(f"voice/state reporter error (ignored): {exc}")
