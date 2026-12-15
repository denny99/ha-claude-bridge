import json
from collections.abc import Callable, Mapping

import httpx
import pytest

from ha_claude_bridge.agent import FALLBACK_EMPTY, ToolStep
from ha_claude_bridge.config import Config
from ha_claude_bridge.hermes import (
    FALLBACK_AUTH,
    FALLBACK_BUSY,
    FALLBACK_ERROR,
    FALLBACK_TIMEOUT,
    FALLBACK_UNREACHABLE,
    INSTRUCTIONS_PATH,
    HermesRunner,
)

BASE = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_IDS": "1",
    "HA_URL": "http://ha:8123",
    "HA_TOKEN": "h",
    "HERMES_URL": "http://hermes:8642",
    "HERMES_API_KEY": "secret",
    "SESSION_TTL_MINUTES": "30",
}


def sse(*events: Mapping[str, object]) -> bytes:
    out = b""
    for event in events:
        out += f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
        out += b": keepalive\n\n"
    return out


def delta(text: str) -> dict[str, object]:
    return {"type": "response.output_text.delta", "delta": text}


def tool_call(name: str, arguments: str) -> dict[str, object]:
    return {
        "type": "response.output_item.added",
        "item": {"type": "function_call", "name": name, "arguments": arguments},
    }


COMPLETED: dict[str, object] = {"type": "response.completed", "response": {"output": []}}


class Recorder:
    def __init__(self, respond: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    def body(self, index: int = -1) -> dict[str, object]:
        parsed: dict[str, object] = json.loads(self.requests[index].content)
        return parsed


def make(
    respond: Callable[[httpx.Request], httpx.Response],
    env: dict[str, str] | None = None,
    clock: Callable[[], float] | None = None,
) -> tuple[HermesRunner, Recorder]:
    recorder = Recorder(respond)
    runner = HermesRunner(
        Config.from_env({**BASE, **(env or {})}),
        transport=httpx.MockTransport(recorder),
        clock=clock or (lambda: 0.0),
    )
    return runner, recorder


def ok(*events: Mapping[str, object]) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(
        200, content=sse(*events), headers={"content-type": "text/event-stream"}
    )


async def test_streams_text_and_sends_responses_request() -> None:
    runner, rec = make(ok(delta("Die Spülmaschine "), delta("lief um 14:02."), COMPLETED))
    answer = await runner.run((1, None), "Wann lief die Spülmaschine?")

    assert answer == "Die Spülmaschine lief um 14:02."
    req = rec.requests[0]
    assert req.url == "http://hermes:8642/v1/responses"
    assert req.headers["Authorization"] == "Bearer secret"
    assert req.headers["X-Hermes-Session-Key"] == "telegram-1"
    body = rec.body()
    assert body["input"] == "Wann lief die Spülmaschine?"
    assert body["stream"] is True
    assert body["instructions"] == INSTRUCTIONS_PATH.read_text(encoding="utf-8")
    assert "model_options" not in body


async def test_effort_is_sent_when_configured() -> None:
    runner, rec = make(ok(delta("ok"), COMPLETED), {"HERMES_EFFORT": "medium"})
    await runner.run((1, None), "x")
    assert rec.body()["model_options"] == {"reasoning_effort": "medium"}


async def test_follow_up_reuses_conversation_per_topic() -> None:
    runner, rec = make(ok(delta("ok"), COMPLETED))
    await runner.run((1, None), "a")
    await runner.run((1, None), "b")
    await runner.run((1, 7), "c")

    general_1, general_2, topic = (rec.body(i)["conversation"] for i in range(3))
    assert general_1 == general_2
    assert topic != general_1
    assert runner.active_sessions() == 2


async def test_reset_starts_a_new_hermes_conversation() -> None:
    runner, rec = make(ok(delta("ok"), COMPLETED))
    await runner.run((1, None), "a")
    assert runner.reset((1, None)) is True
    assert runner.reset((1, None)) is False
    await runner.run((1, None), "b")
    assert rec.body(0)["conversation"] != rec.body(1)["conversation"]


async def test_idle_session_expires_after_ttl() -> None:
    now = [0.0]
    runner, rec = make(ok(delta("ok"), COMPLETED), clock=lambda: now[0])
    await runner.run((1, None), "a")
    now[0] = 31 * 60
    assert runner.active_sessions() == 0
    await runner.run((1, None), "b")
    assert rec.body(0)["conversation"] != rec.body(1)["conversation"]


async def test_tool_calls_are_reported_as_steps() -> None:
    steps: list[ToolStep] = []
    runner, _ = make(
        ok(
            tool_call("ha_get_state", '{"entity_id": "sun.sun"}'),
            {"type": "response.output_item.added", "item": {"type": "function_call_output"}},
            tool_call("web_search", "kaputtes json"),
            delta("fertig"),
            COMPLETED,
        )
    )
    await runner.run((1, None), "x", steps.append)
    assert steps == [
        ToolStep(name="ha_get_state", input={"entity_id": "sun.sun"}),
        ToolStep(name="web_search", input={}),
    ]


async def test_failing_step_callback_does_not_break_the_run() -> None:
    def explode(_: ToolStep) -> None:
        raise RuntimeError("kaputt")

    runner, _ = make(ok(tool_call("ha_get_state", "{}"), delta("trotzdem"), COMPLETED))
    assert await runner.run((1, None), "x", explode) == "trotzdem"


async def test_completed_output_is_used_when_nothing_streamed() -> None:
    completed = {
        "type": "response.completed",
        "response": {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "Ganz."}]}]
        },
    }
    runner, _ = make(ok(completed))
    assert await runner.run((1, None), "x") == "Ganz."


async def test_empty_reply_gets_fallback() -> None:
    runner, _ = make(ok(COMPLETED))
    assert await runner.run((1, None), "x") == FALLBACK_EMPTY


async def test_failed_response_returns_error_text() -> None:
    failed = {"type": "response.failed", "response": {"error": {"message": "upstream 529"}}}
    runner, _ = make(ok(delta("halb"), failed))
    assert await runner.run((1, None), "x") == FALLBACK_ERROR


@pytest.mark.parametrize(
    ("status", "reply"),
    [(401, FALLBACK_AUTH), (429, FALLBACK_BUSY), (500, FALLBACK_ERROR)],
)
async def test_http_errors_become_german_replies(status: int, reply: str) -> None:
    runner, _ = make(lambda _: httpx.Response(status, json={"error": "nope"}))
    assert await runner.run((1, None), "x") == reply


@pytest.mark.parametrize(
    ("exc", "reply"),
    [
        (httpx.ConnectError("refused"), FALLBACK_UNREACHABLE),
        (httpx.ReadTimeout("slow"), FALLBACK_TIMEOUT),
    ],
)
async def test_transport_errors_become_german_replies(exc: Exception, reply: str) -> None:
    def boom(_: httpx.Request) -> httpx.Response:
        raise exc

    runner, _ = make(boom)
    assert await runner.run((1, None), "x") == reply
