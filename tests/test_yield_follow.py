"""A run that yields to a subagent: its answer must reach the satellite.

When the agent hands work to a subagent (``sessions_yield``) its turn ends
without an answer. The answer is a separate run in the same session, started
when the subagent reports. The integration follows that run and announces its
reply where the question was asked.

A scripted gateway drives these tests: agent events are pushed in, and the
``agent.wait`` and ``chat.history`` calls are answered from a script.
"""

import asyncio
from types import SimpleNamespace

import pytest

from tests._conversation_loader import load_conversation_module

_conv_plain = load_conversation_module(streaming="none")
_conv_stream = load_conversation_module(streaming="primary")

RUN = "r1"
CHILD = "child-1"
FOLLOW = "follow-1"
SESSION = "agent:main:main"
OPTIONS = {
    "background_grace": 0.05,
    "proactive_satellite": "assist_satellite.kitchen",
}


def _lifecycle(run_id: str, phase: str, session: str = SESSION, **data) -> dict:
    return {
        "payload": {
            "runId": run_id,
            "stream": "lifecycle",
            "sessionKey": session,
            "data": {"phase": phase, **data},
        }
    }


def _text(run_id: str, text: str) -> dict:
    return {"payload": {"runId": run_id, "output": text, "stream": "assistant"}}


def _reply(text: str, **extra) -> dict:
    return {"status": "ok", "endedAt": 2000, "payloads": [{"text": text}], **extra}


class _Services:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data, blocking))


class _Hass:
    def __init__(self) -> None:
        self.services = _Services()

    def async_create_background_task(self, coro, name=None):
        return asyncio.create_task(coro)


class _Entry:
    entry_id = "e1"
    data: dict = {}

    def __init__(self, options: dict) -> None:
        self.options = options


class _Env:
    """Entity and client on a scripted gateway."""

    def __init__(self, mod, options: dict | None = None) -> None:
        self.mod = mod
        self.client = mod.OpenClawGatewayClient("localhost", 1, None, timeout=5.0)
        self.client._resolved_agent_id = "main"
        self.client._gateway._connected = True
        self.client._gateway.send_request = self._send_request
        self.client._spawn_grace = 0.15
        self.client._agent_wait_ms = 100
        self.client._agent_wait_pause = 0.02
        self.client._history_settle = 0.2
        self.entity = mod.OpenClawConversationEntity(
            _Entry({**OPTIONS, **(options or {})}), self.client
        )
        self.entity.hass = _Hass()
        self.outcomes: dict[str, dict] = {}
        self.history: list[dict] = []
        self.wait_supported = True
        self.requests: list[tuple[str, dict]] = []

    async def _send_request(self, method=None, params=None, timeout=None, **_kw):
        self.requests.append((method, params))
        if method == "agent":
            return {"payload": {"runId": RUN, "status": "accepted"}}
        if not self.client._gateway._connected:
            raise self.mod.GatewayConnectionError("Not connected to Gateway")
        if method == "agent.wait":
            if not self.wait_supported:
                raise RuntimeError("unknown method: agent.wait")
            run_id = params["runId"]
            loop = asyncio.get_running_loop()
            until = loop.time() + params["timeoutMs"] / 1000
            while run_id not in self.outcomes and loop.time() < until:
                await asyncio.sleep(0.01)
            return {"payload": self.outcomes.get(run_id, {"status": "timeout"})}
        if method == "chat.history":
            return {"payload": {"messages": self.history}}
        raise AssertionError(f"unexpected request {method}")

    def event(self, *events: dict) -> None:
        for event in events:
            self.client._handle_agent_event(event)

    def final_response(self, *children: str, yielded: bool = True) -> None:
        """The gateway's second answer to ``agent``: the run's result."""
        self.client._gateway._on_unmatched_response(
            {
                "type": "res",
                "ok": True,
                "payload": {
                    "runId": RUN,
                    "status": "ok",
                    "result": {
                        "payloads": [],
                        "meta": {"yielded": yielded},
                        "acceptedSessionSpawns": [
                            {
                                "runId": child,
                                "childSessionKey": f"agent:main:subagent:{child}",
                                "expectsCompletionMessage": True,
                            }
                            for child in children
                        ],
                    },
                },
            }
        )

    def drop_connection(self) -> None:
        self.client._gateway._connected = False

    def reconnect(self) -> None:
        self.client._gateway._connected = True
        self.client._on_gateway_connected()

    async def ask(self, device_id=None, wait: bool = True):
        user_input = SimpleNamespace(
            text="what changed in Screen Time?",
            language="en",
            agent_id="agent",
            conversation_id="c1",
            device_id=device_id,
        )
        task = asyncio.create_task(
            self.entity._async_handle_message(
                user_input, self.mod.conversation.ChatLog()
            )
        )
        return await asyncio.wait_for(task, 2) if wait else task

    async def ask_and_yield(self, *children: str) -> None:
        """Ask, hear the holding phrase, then the run yields to its subagents."""
        result = await self.ask()
        assert result.response.speech == self.mod.DEFAULT_HOLDING_PHRASE
        self.event(_lifecycle(RUN, "end", yielded=True))
        self.final_response(*children)

    async def settle(self, seconds: float = 0.3) -> None:
        await asyncio.sleep(seconds)

    @property
    def announced(self) -> list[str]:
        return [call[2]["message"] for call in self.entity.hass.services.calls]

    def assert_nothing_tracked(self) -> None:
        assert self.client._agent_runs == {}
        assert self.client._follow_origins == []
        assert self.client._candidates == {}


class TestFollowUpIsSpoken:
    @pytest.mark.asyncio
    async def test_the_answer_after_a_yield_is_announced(self) -> None:
        """The case from the field: silent run, yield, answer 20 seconds on."""
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        await env.settle()
        assert env.announced == [], "the yielding run has no answer of its own"

        env.event(
            _lifecycle(CHILD, "end", session="agent:main:subagent:child-1"),
            _lifecycle(FOLLOW, "start"),
            _text(FOLLOW, "Screen Time now"),
        )
        env.outcomes[FOLLOW] = _reply("Screen Time now does X.")
        env.event(_lifecycle(FOLLOW, "end"))
        await env.settle()

        assert env.announced == ["Screen Time now does X."]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_it_goes_to_the_satellite_that_asked(self, monkeypatch) -> None:
        env = _Env(_conv_plain)
        monkeypatch.setattr(_conv_plain.er, "async_get", lambda _hass: "registry")
        monkeypatch.setattr(
            _conv_plain.er,
            "async_entries_for_device",
            lambda _reg, _device: [
                SimpleNamespace(
                    domain="assist_satellite", entity_id="assist_satellite.study"
                )
            ],
        )
        await env.ask(device_id="dev-1")
        env.event(_lifecycle(RUN, "end", yielded=True))
        env.final_response(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("Done")
        await env.settle()
        assert env.entity.hass.services.calls[0][2]["entity_id"] == (
            "assist_satellite.study"
        )

    @pytest.mark.asyncio
    async def test_a_follow_up_that_yields_again_is_followed_on(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = {"status": "ok", "endedAt": 2000, "yielded": True}
        env.event(_lifecycle(FOLLOW, "end", yielded=True))
        await env.settle(0.1)
        env.event(_lifecycle("follow-2", "start"))
        env.outcomes["follow-2"] = _reply("Final answer")
        await env.settle()
        assert env.announced == ["Final answer"]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_a_failed_follow_up_says_so(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = {"status": "error", "endedAt": 2000, "error": "boom"}
        await env.settle()
        assert env.announced == [_conv_plain.BACKGROUND_ERROR_PHRASE]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_an_aborted_follow_up_says_so(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = {"status": "timeout", "endedAt": 2000}
        await env.settle()
        assert env.announced == [_conv_plain.BACKGROUND_ERROR_PHRASE]


class TestWhichRunIsTheFollowUp:
    @pytest.mark.asyncio
    async def test_a_turn_started_before_the_subagent_ends_is_passed_over(
        self,
    ) -> None:
        """A message typed in another client meanwhile is not the answer."""
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(_lifecycle("typed-elsewhere", "start"))
        env.outcomes["typed-elsewhere"] = _reply("Reply to the other client")
        env.event(_lifecycle("typed-elsewhere", "end"))
        await env.settle()
        assert env.announced == []

        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("The real answer")
        await env.settle()
        assert env.announced == ["The real answer"]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_a_subagent_that_ended_before_the_yield_counts(self) -> None:
        env = _Env(_conv_plain)
        await env.ask()
        env.event(_lifecycle(CHILD, "end", session="x"))
        env.event(_lifecycle(RUN, "end", yielded=True))
        env.final_response(CHILD)
        env.event(_lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("Quick answer")
        await env.settle()
        assert env.announced == ["Quick answer"]

    @pytest.mark.asyncio
    async def test_events_before_the_final_response_are_not_lost(self) -> None:
        """The follow-up may start before the list of subagents arrives."""
        env = _Env(_conv_plain)
        await env.ask()
        env.event(
            _lifecycle(RUN, "end", yielded=True),
            _lifecycle(CHILD, "end", session="x"),
            _lifecycle(FOLLOW, "start"),
        )
        env.final_response(CHILD)
        env.outcomes[FOLLOW] = _reply("Answer")
        await env.settle()
        assert env.announced == ["Answer"]

    @pytest.mark.asyncio
    async def test_one_of_several_subagents_ending_is_enough(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD, "child-2")
        env.event(_lifecycle("child-2", "end", session="y"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("Answer")
        await env.settle()
        assert env.announced == ["Answer"]

    @pytest.mark.asyncio
    async def test_a_run_in_another_session_is_never_the_follow_up(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(
            _lifecycle(CHILD, "end", session="x"),
            _lifecycle("other", "start", session="agent:main:telegram"),
        )
        env.outcomes["other"] = _reply("Not ours")
        await env.settle()
        assert env.announced == []

    @pytest.mark.asyncio
    async def test_without_a_subagent_list_the_next_run_is_taken(self) -> None:
        """An older gateway: no final response, no agent.wait."""
        env = _Env(_conv_plain)
        env.wait_supported = False
        await env.ask()
        env.event(_lifecycle(RUN, "end", yielded=True))
        await env.settle(0.05)
        env.event(_lifecycle(FOLLOW, "start"), _text(FOLLOW, "From the events"))
        await env.settle(0.05)
        assert env.announced == [], "still waiting for the list of subagents"
        env.event(_lifecycle(FOLLOW, "end"))
        await env.settle()
        assert env.announced == ["From the events"]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_a_run_that_did_not_yield_claims_no_later_run(self) -> None:
        env = _Env(_conv_plain)
        await env.ask()
        env.event(_text(RUN, "Answer"), _lifecycle(RUN, "end"))
        env.final_response(yielded=False)
        await env.settle()
        env.event(_lifecycle("someone-else", "start"))
        assert env.announced == ["Answer"]
        env.assert_nothing_tracked()


    @pytest.mark.asyncio
    async def test_other_sessions_ending_do_not_crowd_out_the_follow_up(
        self,
    ) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        for number in range(3000):
            env.event(_lifecycle(f"busy-{number}", "end", session="agent:main:cron"))
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("Answer")
        await env.settle()
        assert env.announced == ["Answer"]


class TestReplyText:
    @pytest.mark.asyncio
    async def test_events_decide_when_the_gateway_has_no_record_of_the_run(
        self,
    ) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(
            _lifecycle(CHILD, "end", session="x"),
            _lifecycle(FOLLOW, "start"),
            _text(FOLLOW, "Only in the events"),
            _lifecycle(FOLLOW, "end"),
        )
        await env.settle(0.6)
        assert env.announced == ["Only in the events"]

    @pytest.mark.asyncio
    async def test_the_gateways_record_wins_over_the_stream(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(
            _lifecycle(CHILD, "end", session="x"),
            _lifecycle(FOLLOW, "start"),
            _text(FOLLOW, "Half a sent"),
        )
        env.outcomes[FOLLOW] = {
            "status": "ok",
            "endedAt": 2000,
            "payloads": [{"text": "First part."}, {"mediaUrl": "x"}, {"text": "Second."}],
        }
        await env.settle()
        assert env.announced == ["First part.\n\nSecond."]

    @pytest.mark.asyncio
    async def test_a_record_without_text_falls_back_to_the_stream(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(
            _lifecycle(CHILD, "end", session="x"),
            _lifecycle(FOLLOW, "start"),
            _text(FOLLOW, "Streamed answer"),
        )
        env.outcomes[FOLLOW] = {"status": "ok", "endedAt": 2000}
        await env.settle()
        assert env.announced == ["Streamed answer"]


class TestDroppedConnection:
    @pytest.mark.asyncio
    async def test_a_run_that_ended_while_disconnected_is_still_announced(
        self,
    ) -> None:
        env = _Env(_conv_plain)
        await env.ask()
        env.drop_connection()
        env.outcomes[RUN] = _reply("Answered while you were away")
        env.reconnect()
        await env.settle()
        assert env.announced == ["Answered while you were away"]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_a_run_still_going_after_a_reconnect_is_awaited(self) -> None:
        env = _Env(_conv_plain)
        await env.ask()
        env.drop_connection()
        env.reconnect()
        await env.settle()
        assert env.announced == []
        env.event(_text(RUN, "Late answer"), _lifecycle(RUN, "end"))
        await env.settle()
        assert env.announced == ["Late answer"]

    @pytest.mark.asyncio
    async def test_a_yield_missed_while_disconnected_is_followed(self) -> None:
        env = _Env(_conv_plain)
        await env.ask()
        env.drop_connection()
        env.outcomes[RUN] = {"status": "ok", "endedAt": 1000, "yielded": True}
        env.reconnect()
        await env.settle(0.1)
        env.event(_lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("Answer")
        await env.settle()
        assert env.announced == ["Answer"]

    @pytest.mark.asyncio
    async def test_a_follow_up_whose_start_was_missed_is_found_by_its_end(
        self,
    ) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.drop_connection()
        env.outcomes[RUN] = {"status": "ok", "endedAt": 1000, "yielded": True}
        env.reconnect()
        await env.settle(0.05)
        env.outcomes[FOLLOW] = _reply("Caught at the end")
        env.event(_lifecycle(FOLLOW, "end"))
        await env.settle()
        assert env.announced == ["Caught at the end"]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_a_follow_up_missed_entirely_is_read_from_the_history(
        self,
    ) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.drop_connection()
        env.outcomes[RUN] = {"status": "ok", "endedAt": 1000, "yielded": True}
        env.history = [
            {"role": "assistant", "content": "An older reply", "timestamp": 900},
            {"role": "user", "content": "what changed?", "timestamp": 950},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Missed answer"}],
                "__openclaw": {"recordTimestampMs": 1500},
            },
        ]
        env.reconnect()
        await env.settle(0.1)
        assert env.announced == [], "waits in case the run is still going"
        await env.settle(0.4)
        assert env.announced == ["Missed answer"]
        env.assert_nothing_tracked()

    @pytest.mark.asyncio
    async def test_an_old_reply_in_the_history_is_not_the_answer(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.drop_connection()
        env.outcomes[RUN] = {"status": "ok", "endedAt": 1000, "yielded": True}
        env.history = [
            {"role": "assistant", "content": "An older reply", "timestamp": 900}
        ]
        env.reconnect()
        await env.settle(0.5)
        assert env.announced == []
        env.event(_lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("The answer")
        await env.settle()
        assert env.announced == ["The answer"]

    @pytest.mark.asyncio
    async def test_a_follow_up_still_running_beats_the_history(self) -> None:
        """A partial reply in the history is not spoken while the run goes on."""
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.drop_connection()
        env.outcomes[RUN] = {"status": "ok", "endedAt": 1000, "yielded": True}
        env.history = [
            {"role": "assistant", "content": "Let me check one more thing", "timestamp": 1500}
        ]
        env.reconnect()
        await env.settle(0.1)
        env.outcomes[FOLLOW] = _reply("The complete answer")
        env.event(_lifecycle(FOLLOW, "end"))
        await env.settle(0.5)
        assert env.announced == ["The complete answer"]

    @pytest.mark.asyncio
    async def test_a_drop_while_waiting_on_the_follow_up_is_survived(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        await env.settle(0.05)
        env.drop_connection()
        await env.settle(0.2)
        env.outcomes[FOLLOW] = _reply("Answer after the drop")
        env.reconnect()
        await env.settle()
        assert env.announced == ["Answer after the drop"]
        env.assert_nothing_tracked()


class TestWhileWaiting:
    @pytest.mark.asyncio
    async def test_the_thread_is_not_also_read_out_as_a_proactive_message(
        self,
    ) -> None:
        env = _Env(_conv_plain)
        spoken: list[str] = []
        env.client.set_proactive_handler(spoken.append)
        await env.ask_and_yield(CHILD)
        env.client._last_local_turn = 0.0  # long after the suppression tail
        env.client._handle_session_message(
            {"payload": {"message": {"role": "assistant", "content": "Checking"}}}
        )
        assert spoken == []

    @pytest.mark.asyncio
    async def test_unloading_stops_the_wait_and_forgets_the_run(self) -> None:
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        env.event(_lifecycle(FOLLOW, "start"))
        for task in list(env.entity._background_tasks):
            task.cancel()
        await env.settle(0.1)
        env.assert_nothing_tracked()
        assert env.announced == []

    @pytest.mark.asyncio
    async def test_the_wait_gives_up_at_its_budget(self, monkeypatch) -> None:
        monkeypatch.setattr(_conv_plain, "BACKGROUND_MAX_SECONDS", 0.3)
        env = _Env(_conv_plain)
        await env.ask_and_yield(CHILD)
        await env.settle(0.6)
        assert env.announced == [_conv_plain.BACKGROUND_TIMEOUT_PHRASE]
        env.assert_nothing_tracked()


class TestYieldWithinTheTurn:
    @pytest.mark.asyncio
    async def test_a_silent_yield_speaks_the_holding_phrase(self) -> None:
        env = _Env(_conv_plain, {"background_grace": 1})
        task = await env.ask(wait=False)
        await asyncio.sleep(0.05)
        env.event(_lifecycle(RUN, "end", yielded=True))
        result = await asyncio.wait_for(task, 2)
        assert result.response.speech == _conv_plain.DEFAULT_HOLDING_PHRASE
        env.final_response(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("Here it is")
        await env.settle()
        assert env.announced == ["Here it is"]

    @pytest.mark.asyncio
    async def test_words_before_the_yield_are_the_holding_line(self) -> None:
        env = _Env(_conv_plain, {"background_grace": 1})
        task = await env.ask(wait=False)
        await asyncio.sleep(0.05)
        env.event(_text(RUN, "I'm checking that now."))
        env.event(_lifecycle(RUN, "end", yielded=True))
        result = await asyncio.wait_for(task, 2)
        assert result.response.speech == "I'm checking that now."
        env.final_response(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("It changed twice")
        await env.settle()
        assert env.announced == ["It changed twice"]

    @pytest.mark.asyncio
    async def test_a_streamed_reply_that_yields_is_followed(self) -> None:
        env = _Env(_conv_stream, {"background_grace": 1, "streaming_enabled": True})
        task = await env.ask(wait=False)
        await asyncio.sleep(0.05)
        env.event(_text(RUN, "Let me look."))
        env.event(_lifecycle(RUN, "end", yielded=True))
        await asyncio.wait_for(task, 2)
        env.final_response(CHILD)
        env.event(_lifecycle(CHILD, "end", session="x"), _lifecycle(FOLLOW, "start"))
        env.outcomes[FOLLOW] = _reply("Found it")
        await env.settle()
        assert env.announced == ["Found it"]


class TestFinalResponseFrame:
    @pytest.mark.asyncio
    async def test_a_second_response_to_a_settled_request_is_handed_on(self) -> None:
        """``agent`` answers twice; the second answer carries the subagents."""
        env = _Env(_conv_plain)
        seen: list[dict] = []
        env.client._gateway._on_unmatched_response = seen.append
        frame = {"type": "res", "id": "gone", "ok": True, "payload": {"runId": RUN}}
        await env.client._gateway._handle_message(frame)
        assert seen == [frame]

    @pytest.mark.asyncio
    async def test_only_subagents_that_owe_a_completion_are_awaited(self) -> None:
        env = _Env(_conv_plain)
        await env.ask()
        env.client._handle_final_response(
            {
                "ok": True,
                "payload": {
                    "runId": RUN,
                    "result": {
                        "acceptedSessionSpawns": [
                            {"runId": "a", "expectsCompletionMessage": True},
                            {"runId": "b", "expectsCompletionMessage": False},
                            {"runId": "c"},
                            "junk",
                        ]
                    },
                },
            }
        )
        assert env.client._follow_origins[0].children == {"a"}

    @pytest.mark.asyncio
    async def test_a_failed_or_foreign_response_is_ignored(self) -> None:
        env = _Env(_conv_plain)
        await env.ask()
        env.client._handle_final_response({"ok": False, "error": {"code": "X"}})
        env.client._handle_final_response(
            {"ok": True, "payload": {"runId": "not-ours", "result": {}}}
        )
        assert env.client._follow_origins[0].children is None


class TestRecordedGateway:
    """Frames recorded from a real Gateway, replayed through the client.

    The recording is one question whose turn starts a subagent and yields;
    the subagent answers four seconds later and a follow-up run gives the
    reply. It pins what the tests above assume about the Gateway's frames.
    """

    @pytest.mark.asyncio
    async def test_the_recorded_yielded_turn_is_followed_to_its_answer(self) -> None:
        import json
        from pathlib import Path

        recording = json.loads(
            (Path(__file__).parent / "fixtures" / "yielded_turn_frames.json").read_text()
        )
        frames = recording["frames"]
        responses = [frame for frame in frames if frame["type"] == "res"]
        accepted, final, waited = responses
        assert accepted["payload"]["status"] == "accepted"
        run_id = accepted["payload"]["runId"]

        env = _Env(_conv_plain)
        client = env.client

        async def send_request(method=None, params=None, timeout=None, **_kw):
            env.requests.append((method, params))
            if method == "agent":
                return accepted
            if method == "agent.wait":
                # The recorded answer, given once the run's events have played.
                assert params["runId"] == waited["payload"]["runId"]
                while not replayed.is_set():
                    await asyncio.sleep(0.01)
                return waited
            raise AssertionError(f"unexpected request {method}")

        client._gateway.send_request = send_request
        replayed = asyncio.Event()
        result = await env.ask()
        assert result.response.speech == _conv_plain.DEFAULT_HOLDING_PHRASE

        for frame in frames:
            if frame in (accepted, waited):
                continue
            await client._gateway._handle_message(frame)
        origin = client._follow_origins[0]
        assert origin.run_id == run_id and origin.yielded
        assert len(origin.children) == 1
        replayed.set()
        await env.settle()

        assert env.announced == ["ROUTE_YIELD_FINAL"]
        assert [method for method, _ in env.requests].count("agent.wait") == 1
        env.assert_nothing_tracked()
