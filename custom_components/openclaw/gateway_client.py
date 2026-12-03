"""High-level OpenClaw Gateway API client."""

import asyncio
import logging
import time
import uuid
from typing import Any, AsyncIterator, Callable

from .const import (
    AGENT_WAIT_MS,
    BACKGROUND_MAX_SECONDS,
    HISTORY_SETTLE_SECONDS,
    PROACTIVE_SUPPRESS_SECONDS,
    YIELD_SPAWN_GRACE_SECONDS,
)
from .exceptions import (
    AgentExecutionError,
    GatewayAuthenticationError,
    GatewayConnectionError,
    GatewayTimeoutError,
    GatewayUpgradeRejectedError,
    GatewayTLSConfigurationError,
    ProtocolError,
)
from .gateway import GatewayProtocol

_LOGGER = logging.getLogger(__name__)


class AgentRunQuiet(Exception):
    """A run that had started replying stopped producing output for a while.

    The run is still going and still tracked: hand it to ``wait_run`` to
    finish it (for example in the background).
    """

    def __init__(self, agent_run: "AgentRun") -> None:
        super().__init__(f"Agent run {agent_run.run_id} went quiet")
        self.agent_run = agent_run


class AgentRun:
    """Tracks an agent run and buffers its events."""

    def __init__(self, run_id: str, stream: bool = False) -> None:
        """Initialize agent run tracker."""
        self.run_id = run_id
        self.status: str | None = None
        self.summary: str | None = None
        self.complete_event = asyncio.Event()
        # Gateway sends cumulative text, not incremental
        self._full_text: str = ""
        # Assistant item whose text is buffered, so delta-only events extend
        # the right item instead of a previous one.
        self._text_item_id: str | None = None
        self._stream_queue: asyncio.Queue[str | None] | None = (
            asyncio.Queue() if stream else None
        )
        self._streamed_any = False
        # Set once the completion sentinel has been dequeued, so a consumer
        # that peeked the sentinel (grace race) doesn't wait for a second one.
        self._stream_done = False
        # Session the run was sent to.
        self.session_key: str | None = None
        # The agent handed work to a subagent and ended this turn without an
        # answer (``sessions_yield``). The answer arrives as a separate run in
        # the same session: the follow-up.
        self.yielded = False
        # Set by the caller that will finish the run with ``wait_run``, which
        # then waits for the follow-up of a yielded run. The fields below
        # belong to that wait.
        self.follow_yield = False
        # Subagents that owe this run a completion; None until the gateway's
        # final response reports them.
        self.children: set[str] | None = None
        # Starts and ends of other runs in this run's session, in order,
        # since this run started: (kind, run id). The follow-up is among them.
        self.session_log: list[tuple[str, str]] = []
        # Runs that ended in other sessions (subagents run there), with the
        # length of ``session_log`` at that moment.
        self.other_ends: dict[str, int] = {}
        self.yield_index = 0
        self.yielded_at = 0.0
        # Events were missed (the connection dropped), so a subagent's end may
        # never be seen: stop requiring it.
        self.gate_lost = False
        # Set whenever the log or ``children`` changes.
        self.changed = asyncio.Event()
        # Connection count when this run last looked, so a reconnect between
        # two waits is not missed.
        self.seen_epoch = 0
        # Follow-up runs tracked for this run.
        self.chain: list["AgentRun"] = []

    def add_output(self, output: str) -> None:
        """Add output to buffer. Gateway sends cumulative text, extract only new chars."""
        if not output:
            return

        if self._full_text and output.strip() in ("[]", "{}"):
            _LOGGER.debug(
                "Ignoring structural text update for %s: %s",
                self.run_id,
                output.strip(),
            )
            return

        # Gateway sends full text each time, only append what's new
        if output.startswith(self._full_text):
            # This is cumulative text, extract new portion
            new_text = output[len(self._full_text) :]
            if new_text:
                self._full_text = output
                _LOGGER.debug(
                    "Added %d new chars to %s (total: %d)",
                    len(new_text),
                    self.run_id,
                    len(self._full_text),
                )
        else:
            # Text that does not extend the buffer starts a new assistant item
            # (e.g. the answer after a tool call) or corrects the text: replace
            # it. This is routine for multi-item runs, so it is not a warning.
            _LOGGER.debug(
                "New assistant text for %s replaces the buffer (was: %d, now: %d)",
                self.run_id,
                len(self._full_text),
                len(output),
            )
            new_text = output
            if (
                self._streamed_any
                and not self._full_text[-1:].isspace()
                and not output[:1].isspace()
            ):
                # Streamed text cannot be taken back, so the new item follows
                # what was already sent. Separate the two so speech and the
                # chat log do not run them together ("check.It's 72").
                new_text = "\n\n" + output
            self._full_text = output

        if new_text and self._stream_queue is not None:
            self._stream_queue.put_nowait(new_text)
            self._streamed_any = True

    def add_delta(self, delta: str, item_id: str | None = None) -> None:
        """Add incremental text from a delta-only assistant event.

        Newer gateways send the full ``text`` snapshot only on an item's first
        assistant event and ``delta`` alone afterwards. A delta for a different
        item starts that item's text, matching how a new item's snapshot
        replaces the previous one in ``add_output``.
        """
        if not delta:
            return
        if item_id and self._text_item_id and item_id != self._text_item_id:
            self._text_item_id = item_id
            self.add_output(delta)
            return
        if item_id:
            self._text_item_id = item_id
        self.add_output(self._full_text + delta)

    def set_complete(self, status: str, summary: str | None = None) -> None:
        """Mark run as complete."""
        self.status = status
        self.summary = summary
        self.complete_event.set()
        if self._stream_queue is not None:
            # Only surface a summary as streamed content on success. On error the
            # summary is an internal diagnostic (e.g. a stopReason); streaming it
            # would speak the raw error via TTS and, by setting had_content, would
            # suppress the conversation entity's friendly error fallback.
            # stream_agent_request still raises on error status once the queue
            # drains, so the caller fails cleanly.
            if status == "ok" and summary and not self._streamed_any:
                self._stream_queue.put_nowait(summary)
                self._streamed_any = True
            self._stream_queue.put_nowait(None)

    def get_response(self) -> str:
        """Get assembled response."""
        if self.summary:
            return self.summary
        return self._full_text

    async def get_chunk(self, timeout: float) -> str | None:
        """Await the next streamed chunk; None is the completion sentinel.

        Used to peek for first content during the grace race. Raises
        asyncio.TimeoutError when nothing arrives in time — safe to cancel:
        a queued item is never lost by a cancelled get().
        """
        if self._stream_queue is None:
            self._stream_queue = asyncio.Queue()
        if self._stream_done:
            return None
        chunk = await asyncio.wait_for(self._stream_queue.get(), timeout=timeout)
        if chunk is None:
            self._stream_done = True
        return chunk

    async def iter_stream(self, timeout: float) -> AsyncIterator[str]:
        """Yield output chunks until completion or timeout.

        The timeout applies per-chunk: each new chunk resets the clock.
        This prevents long but actively-streaming responses from timing out.
        """
        if self._stream_queue is None:
            self._stream_queue = asyncio.Queue()

        while not self._stream_done:
            try:
                chunk = await asyncio.wait_for(
                    self._stream_queue.get(), timeout=timeout
                )
            except asyncio.TimeoutError as err:
                raise GatewayTimeoutError(
                    "Agent response timeout"
                ) from err
            if chunk is None:
                self._stream_done = True
                break
            yield chunk


class OpenClawGatewayClient:
    """High-level Gateway API client with event buffering."""

    def __init__(
        self,
        host: str,
        port: int,
        token: str | None,
        use_ssl: bool = False,
        timeout: int = 30,
        session_key: str = "main",
        agent_id: str | None = None,
        model: str | None = None,
        thinking: str | None = None,
        hass: Any | None = None,
        client_cert: str | None = None,
        client_key: str | None = None,
    ) -> None:
        """Initialize the Gateway client."""
        self._gateway = GatewayProtocol(
            host,
            port,
            token,
            use_ssl,
            hass=hass,
            client_cert=client_cert,
            client_key=client_key,
        )
        self._timeout = timeout
        self._session_key = session_key
        self._agent_id = agent_id
        self._resolved_agent_id: str | None = None
        self._agent_scope_lock = asyncio.Lock()
        self._model = model
        self._thinking = thinking
        self._agent_runs: dict[str, AgentRun] = {}
        # Gateway events may arrive before the RPC acknowledgement returns
        # their runId. Buffer them while agent starts are pending and replay
        # after the run is registered.
        self._pending_agent_starts = 0
        # Runs whose yield is followed, from their start until wait_run ends.
        self._follow_origins: list[AgentRun] = []
        # Runs that started in a followed session and may be a follow-up.
        # Their text is buffered until one is chosen.
        self._candidates: dict[str, AgentRun] = {}
        # Counts (re)connects; the event is replaced and set on each one, to
        # wake waiters.
        self._epoch = 0
        self._reconnected = asyncio.Event()
        self._spawn_grace = YIELD_SPAWN_GRACE_SECONDS
        self._agent_wait_ms = AGENT_WAIT_MS
        self._history_settle = HISTORY_SETTLE_SECONDS
        self._agent_wait_pause = 1.0
        self._early_agent_events: dict[str, list[dict[str, Any]]] = {}

        # Proactive voice: callback invoked with agent-initiated assistant text,
        # and a timestamp of the most recent local agent activity used to
        # suppress echoes of the user's own conversation turns.
        self._proactive_callback: Callable[[str], None] | None = None
        self._last_local_turn: float = 0.0

        # Register event handlers
        self._gateway.on_event("agent", self._handle_agent_event)
        self._gateway.on_event("presence", self._handle_presence_event)
        self._gateway.on_event("session.message", self._handle_session_message)
        self._gateway._on_connected = self._on_gateway_connected
        self._gateway._on_unmatched_response = self._handle_final_response

    @property
    def fatal_error(self) -> Exception | None:
        """Return the fatal error that stopped the gateway connection, if any."""
        return self._gateway._fatal_error

    async def connect(self) -> None:
        """Connect to Gateway.

        Raises:
            GatewayAuthenticationError: If authentication fails.
            GatewayConnectionError: If connection fails or times out.
        """
        await self._gateway.connect()

        # Wait for connection to be established (event-based, no polling)
        try:
            await asyncio.wait_for(
                self._gateway._connected_event.wait(), timeout=5.0
            )
        except asyncio.TimeoutError:
            fatal = self._gateway._fatal_error
            if isinstance(fatal, GatewayAuthenticationError):
                raise fatal
            if isinstance(fatal, GatewayTLSConfigurationError):
                raise fatal
            if isinstance(fatal, ProtocolError):
                raise GatewayConnectionError(str(fatal)) from fatal
            if fatal:
                raise GatewayConnectionError(str(fatal)) from fatal
            status = self._gateway.upgrade_auth_status
            if status is not None:
                raise GatewayUpgradeRejectedError(
                    f"Gateway rejected the connection with HTTP {status}; "
                    "retrying in case the Gateway or a proxy in front of it "
                    "is restarting",
                    status,
                )
            raise GatewayConnectionError(
                f"Connection timeout - Gateway at {self._gateway._host}:"
                f"{self._gateway._port} may not be reachable"
            )

    async def disconnect(self) -> None:
        """Disconnect from Gateway."""
        await self._gateway.disconnect()

    @property
    def connected(self) -> bool:
        """Return whether connected to Gateway."""
        return self._gateway.connected

    @property
    def session_key(self) -> str:
        """Return the active session key."""
        return self._session_key

    def set_session_key(self, session_key: str) -> None:
        """Set the active session key for new requests."""
        self._session_key = session_key

    @property
    def agent_id(self) -> str | None:
        """Return the configured agent ID override."""
        return self._agent_id

    def set_agent_id(self, agent_id: str | None) -> None:
        """Set the configured agent ID override."""
        self._agent_id = agent_id

    @property
    def model(self) -> str | None:
        """Return the configured model override."""
        return self._model

    def set_model(self, model: str | None) -> None:
        """Set the configured model override."""
        self._model = model

    @property
    def thinking(self) -> str | None:
        """Return the configured thinking mode override."""
        return self._thinking

    def set_thinking(self, thinking: str | None) -> None:
        """Set the configured thinking mode override."""
        self._thinking = thinking

    @property
    def _effective_session_key(self) -> str:
        """Build the session key, prefixed with the selected agent ID."""
        agent_id = self._agent_id or self._resolved_agent_id
        if agent_id:
            return f"agent:{agent_id}:{self._session_key}"
        return self._session_key

    async def _ensure_agent_scope(self) -> None:
        """Resolve the gateway default agent for an unscoped session."""
        if self._agent_id or self._resolved_agent_id:
            return
        async with self._agent_scope_lock:
            if self._agent_id or self._resolved_agent_id:
                return
            try:
                response = await self._gateway.send_request(
                    "agents.list", timeout=5.0
                )
            except Exception as err:  # pylint: disable=broad-except
                # Older gateways accept unscoped session keys and may not
                # expose agents.list, so retain the legacy fallback.
                _LOGGER.debug(
                    "Could not resolve the gateway default agent: %s", err
                )
                return
            default_id = response.get("payload", {}).get("defaultId")
            if isinstance(default_id, str) and default_id.strip():
                self._resolved_agent_id = default_id.strip()

    async def _start_agent_run(
        self,
        message: str,
        idempotency_key: str,
        *,
        stream: bool = False,
        follow_yield: bool = False,
    ) -> AgentRun:
        """Send the agent request and return a tracked AgentRun."""
        await self._ensure_agent_scope()
        # Mark local activity so proactive voice suppresses the session echo.
        self._last_local_turn = time.monotonic()
        options: dict[str, Any] = {}
        if self._model:
            options["model"] = self._model
        if self._thinking:
            options["thinking"] = self._thinking

        self._pending_agent_starts += 1
        try:
            response = await self._gateway.send_request(
                method="agent",
                params={
                    "message": message,
                    "sessionKey": self._effective_session_key,
                    "idempotencyKey": idempotency_key,
                    **options,
                },
                timeout=10.0,
            )

            payload = response.get("payload", {})
            run_id = payload.get("runId")

            if not run_id:
                raise AgentExecutionError("No runId in agent response")

            _LOGGER.debug("Agent run started: %s", run_id)

            agent_run = AgentRun(run_id, stream=stream)
            agent_run.session_key = self._effective_session_key
            agent_run.follow_yield = follow_yield
            agent_run.seen_epoch = self._epoch
            self._agent_runs[run_id] = agent_run
            if follow_yield:
                self._follow_origins.append(agent_run)
            self._buffer_agent_payload(agent_run, payload)
            # Preserve arrival order, including any terminal lifecycle event.
            # No await occurs between registration and replay.
            for event in self._early_agent_events.pop(run_id, []):
                self._handle_agent_event(event)
            return agent_run
        finally:
            self._pending_agent_starts -= 1
            if self._pending_agent_starts == 0:
                # Unknown runs must not remain cached after pending starts.
                self._early_agent_events.clear()

    async def send_agent_request(
        self, message: str, idempotency_key: str | None = None
    ) -> str:
        """
        Send agent request and return complete response.

        Handles event buffering automatically.

        Args:
            message: User message to send to agent
            idempotency_key: Optional idempotency key for safe retries

        Returns:
            Complete response from agent

        Raises:
            GatewayTimeoutError: If request times out
            AgentExecutionError: If agent execution fails
        """
        if idempotency_key is None:
            idempotency_key = str(uuid.uuid4())

        _LOGGER.debug("Sending agent request with key: %s", idempotency_key)

        try:
            agent_run = await self._start_agent_run(message, idempotency_key)
            run_id = agent_run.run_id

            try:
                await asyncio.wait_for(
                    agent_run.complete_event.wait(), timeout=self._timeout
                )

                # Check status
                if agent_run.status == "ok":
                    response_text = agent_run.get_response()
                    _LOGGER.debug(
                        "Agent run completed: %s chars",
                        len(response_text),
                    )
                    return response_text

                if agent_run.status == "error":
                    raise AgentExecutionError(
                        f"Agent execution failed: {agent_run.summary}"
                    )

                raise AgentExecutionError(
                    f"Unknown agent status: {agent_run.status}"
                )

            except asyncio.TimeoutError as err:
                _LOGGER.warning(
                    "Agent request timeout after %s seconds", self._timeout
                )
                raise GatewayTimeoutError(
                    "Agent response timeout"
                ) from err

            finally:
                # Clean up run tracker
                self._agent_runs.pop(run_id, None)

        except (GatewayConnectionError, GatewayTimeoutError):
            raise

        except AgentExecutionError:
            raise

        except Exception as err:
            _LOGGER.error(
                "Error in agent request: %s", err, exc_info=True
            )
            raise AgentExecutionError(str(err)) from err

    async def begin_agent_run(
        self,
        message: str,
        idempotency_key: str | None = None,
        *,
        follow_yield: bool = False,
    ) -> AgentRun:
        """Start an agent run without consuming it.

        With ``follow_yield``, a run that hands its work to a subagent and
        yields can be followed to its answer: finish it with ``wait_run``
        once it has ended (check ``agent_run.yielded``).

        Chunks buffer in the run's stream queue from this moment; consume them
        with stream_run(). Splitting start from consumption lets the caller
        race the run against a grace timer and hand it off to a background
        consumer without cancelling a generator mid-flight.
        """
        if idempotency_key is None:
            idempotency_key = str(uuid.uuid4())
        _LOGGER.debug("Beginning agent run with key: %s", idempotency_key)
        return await self._start_agent_run(
            message, idempotency_key, stream=True, follow_yield=follow_yield
        )

    async def wait_run(self, agent_run: AgentRun, timeout: float) -> str:
        """Wait for an already-started run to complete and return its text.

        For detached (background) consumers: the timeout is an overall
        completion budget, not a per-chunk one — a deferred run only needs to
        finish eventually, not stream regularly. Owns run-tracker cleanup,
        so use either wait_run or stream_run for a run, never both.

        A run started with ``follow_yield`` that yielded to a subagent has no
        answer of its own: this then waits, within the same budget, for the
        follow-up run in the session and returns that run's text. It may be
        called for a run that has already ended.

        The wait survives a dropped connection: after a reconnect the run's
        outcome is read from the gateway (``agent.wait``), and a follow-up
        that came and went meanwhile is read from the session history.

        Raises:
            GatewayTimeoutError: If the run doesn't complete within timeout
            AgentExecutionError: If agent execution fails
        """
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            await self._await_end(agent_run, deadline)
            if agent_run.status != "ok":
                raise AgentExecutionError(
                    f"Agent execution failed: {agent_run.summary}"
                )
            if agent_run.yielded and agent_run.follow_yield:
                return await self._follow_yield(agent_run, deadline)
            return agent_run.get_response()
        except asyncio.TimeoutError as err:
            raise GatewayTimeoutError("Agent response timeout") from err
        finally:
            self._forget_run(agent_run)

    # --- Yielded runs ----------------------------------------------------

    @staticmethod
    def _remaining(deadline: float) -> float:
        """Seconds left until the deadline; raises TimeoutError once passed."""
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise asyncio.TimeoutError
        return remaining

    async def _wait_first(
        self, agent_run: AgentRun, event: asyncio.Event, timeout: float
    ) -> str:
        """Wait for ``event`` or a reconnect; say which, or "timeout".

        A reconnect since ``agent_run`` last looked counts, even if it
        happened between two waits.
        """
        if agent_run.seen_epoch != self._epoch:
            agent_run.seen_epoch = self._epoch
            return "reconnected"
        reconnected = self._reconnected
        waits = [
            asyncio.ensure_future(event.wait()),
            asyncio.ensure_future(reconnected.wait()),
        ]
        try:
            await asyncio.wait(
                waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in waits:
                task.cancel()
        if event.is_set():
            return "event"
        if reconnected.is_set():
            agent_run.seen_epoch = self._epoch
            return "reconnected"
        return "timeout"

    async def _read_run(self, run_id: str, wait_ms: int) -> dict[str, Any] | None:
        """Ask the gateway for a run's outcome, waiting up to ``wait_ms`` for it.

        Returns None when the gateway cannot say (no ``agent.wait``, or it was
        refused). A lost connection or an unanswered request raises
        GatewayConnectionError.
        """
        try:
            response = await self._gateway.send_request(
                "agent.wait",
                {"runId": run_id, "timeoutMs": wait_ms},
                timeout=wait_ms / 1000 + 10.0,
            )
        except GatewayConnectionError:
            raise
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("agent.wait is not available for run %s: %s", run_id, err)
            return None
        payload = response.get("payload")
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _outcome_ended(outcome: dict[str, Any] | None) -> str | None:
        """Return "ok" or "error" for a finished run's outcome, else None.

        ``agent.wait`` reports its own wait running out as a bare "timeout";
        a run's own timeout or abort carries the time it ended.
        """
        if not outcome:
            return None
        status = outcome.get("status")
        if status == "ok":
            return "ok"
        if status == "error" or (
            status == "timeout" and outcome.get("endedAt") is not None
        ):
            return "error"
        return None

    @staticmethod
    def _outcome_text(outcome: dict[str, Any]) -> str:
        """Join the reply texts of a finished run's outcome."""
        payloads = outcome.get("payloads")
        if not isinstance(payloads, list):
            return ""
        texts = [
            item["text"].strip()
            for item in payloads
            if isinstance(item, dict)
            and isinstance(item.get("text"), str)
            and item["text"].strip()
        ]
        return "\n\n".join(texts)

    async def _await_end(self, agent_run: AgentRun, deadline: float) -> None:
        """Wait for a run we started to end, across reconnects."""
        while not agent_run.complete_event.is_set():
            woke = await self._wait_first(
                agent_run, agent_run.complete_event, self._remaining(deadline)
            )
            if woke != "reconnected":
                continue
            # Its end may have passed while the connection was down.
            try:
                outcome = await self._read_run(agent_run.run_id, 0)
            except GatewayConnectionError:
                continue
            ended = self._outcome_ended(outcome)
            if ended is None or agent_run.complete_event.is_set():
                continue
            _LOGGER.debug(
                "Run %s ended while disconnected (%s)", agent_run.run_id, ended
            )
            if ended == "ok":
                text = self._outcome_text(outcome)
                if text and text != agent_run.get_response():
                    agent_run.add_output(text)
                if outcome.get("yielded") is True:
                    self._mark_yielded(agent_run)
                agent_run.set_complete("ok", None)
            else:
                error = outcome.get("error")
                agent_run.set_complete(
                    "error", error if isinstance(error, str) else None
                )

    async def _follow_yield(self, origin: AgentRun, deadline: float) -> str:
        """Return the answer to a yielded run: its follow-up run's text.

        A follow-up that yields again is followed on.
        """
        from_index = origin.yield_index
        first_hop = True
        while True:
            found = await self._identify_follow_up(
                origin, from_index, first_hop, deadline
            )
            if isinstance(found, tuple):
                # Recovered from the session history after a reconnect.
                return found[0]
            tracker = self._candidates.pop(found, None) or AgentRun(found)
            tracker.session_key = origin.session_key
            tracker.seen_epoch = self._epoch
            self._agent_runs[found] = tracker
            origin.chain.append(tracker)
            _LOGGER.debug(
                "Run %s yielded; following run %s for the answer",
                origin.run_id,
                found,
            )
            ended, yielded, text = await self._await_outcome(tracker, deadline)
            if ended != "ok":
                raise AgentExecutionError(
                    f"Agent execution failed: {tracker.summary or 'follow-up failed'}"
                )
            if not yielded:
                return text
            first_hop = False
            ends = [
                index
                for index, (kind, run_id) in enumerate(origin.session_log)
                if kind == "end" and run_id == found
            ]
            from_index = ends[-1] if ends else len(origin.session_log)

    def _pick_follow_up(
        self, origin: AgentRun, from_index: int, first_hop: bool
    ) -> str | None:
        """Find the follow-up run in the session log, or None if not there yet.

        The gateway does not name the run that answers a yielded turn. Its own
        CLI uses this rule: the first run that starts in the session after one
        of the turn's subagents has ended. A run that starts before that is
        somebody else's turn (a message typed elsewhere, a heartbeat) and is
        passed over.

        Without the list of subagents (an older gateway, a second hop, or
        events lost to a reconnect) the first run after the yield is taken.
        Accepted edge, as in the CLI: another turn that starts in the session
        after a subagent ended, before the follow-up does, is taken for it.
        """
        children = origin.children if first_hop and not origin.gate_lost else None
        if children is None and first_hop and not origin.gate_lost:
            if time.monotonic() - origin.yielded_at < self._spawn_grace:
                return None  # The final response may still name the subagents.
        # Entries from this position on come after a subagent ended.
        gate = 0
        if children:
            ends = [
                origin.other_ends[child]
                for child in children
                if child in origin.other_ends
            ]
            if not ends:
                return None
            gate = min(ends)
        started: set[str] = set()
        for index, (kind, run_id) in enumerate(origin.session_log):
            if kind == "start":
                started.add(run_id)
            if index < max(from_index, gate):
                continue
            if kind == "start":
                return run_id
            if kind == "end" and run_id not in started:
                # Its start was missed (reconnect); its outcome can be read.
                return run_id
        return None

    async def _identify_follow_up(
        self, origin: AgentRun, from_index: int, first_hop: bool, deadline: float
    ) -> str | tuple[str]:
        """Wait until the follow-up run is known and return its id.

        Returns a 1-tuple holding the answer instead when it could only be
        recovered from the session history.
        """
        while True:
            origin.changed.clear()
            picked = self._pick_follow_up(origin, from_index, first_hop)
            if picked:
                return picked
            timeout = self._remaining(deadline)
            if first_hop and origin.children is None and not origin.gate_lost:
                grace = self._spawn_grace - (time.monotonic() - origin.yielded_at)
                timeout = min(timeout, max(grace, 0.01))
            woke = await self._wait_first(origin, origin.changed, timeout)
            if woke != "reconnected":
                continue
            origin.gate_lost = True
            recovered = await self._recover_from_history(
                origin, from_index, first_hop, deadline
            )
            if recovered:
                return (recovered,)

    async def _history_reply_after(
        self, origin: AgentRun, after_ms: float
    ) -> str | None:
        """Return the session's latest assistant text newer than ``after_ms``."""
        try:
            response = await self._gateway.send_request(
                "chat.history",
                {"sessionKey": origin.session_key, "limit": 20},
                timeout=10.0,
            )
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Could not read session history: %s", err)
            return None
        payload = response.get("payload")
        messages = payload.get("messages") if isinstance(payload, dict) else None
        if not isinstance(messages, list):
            return None
        for message in reversed(messages):
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            meta = message.get("__openclaw")
            stamp = meta.get("recordTimestampMs") if isinstance(meta, dict) else None
            if not isinstance(stamp, (int, float)):
                stamp = message.get("timestamp")
            if not isinstance(stamp, (int, float)) or stamp <= after_ms:
                continue
            text = self._extract_message_text(message)
            if text:
                return text
        return None

    async def _recover_from_history(
        self, origin: AgentRun, from_index: int, first_hop: bool, deadline: float
    ) -> str | None:
        """After a reconnect, find a follow-up reply that was missed entirely.

        Only a reply newer than the yielded run's end counts, and only if no
        run in the session reports within the settle time: one that does is
        still in progress and is followed the normal way instead.
        """
        try:
            outcome = await self._read_run(origin.run_id, 0)
        except GatewayConnectionError:
            return None
        ended_at = outcome.get("endedAt") if outcome else None
        if not isinstance(ended_at, (int, float)):
            return None
        if not await self._history_reply_after(origin, ended_at):
            return None
        settle_until = asyncio.get_running_loop().time() + self._history_settle
        while True:
            origin.changed.clear()
            if self._pick_follow_up(origin, from_index, first_hop):
                return None
            left = min(
                settle_until - asyncio.get_running_loop().time(),
                self._remaining(deadline),
            )
            if left <= 0:
                break
            if await self._wait_first(origin, origin.changed, left) == "reconnected":
                return None  # The caller starts over on the new connection.
        _LOGGER.debug(
            "Run %s: follow-up reply recovered from the session history",
            origin.run_id,
        )
        return await self._history_reply_after(origin, ended_at)

    async def _await_outcome(
        self, tracker: AgentRun, deadline: float
    ) -> tuple[str, bool, str]:
        """Wait for a follow-up run to end: (ended, yielded, text).

        The gateway's own record of the run is the source (``agent.wait``): it
        is exact and survives a reconnect. A gateway without it falls back to
        the run's events.
        """
        loop = asyncio.get_running_loop()
        unconfirmed = 0
        while True:
            self._remaining(deadline)
            asked_at = loop.time()
            try:
                outcome = await self._read_run(tracker.run_id, self._agent_wait_ms)
            except GatewayConnectionError:
                if not self._gateway.connected:
                    await self._wait_first(
                        tracker, asyncio.Event(), self._remaining(deadline)
                    )
                else:
                    await asyncio.sleep(0.5)
                continue
            if outcome is None:
                while not tracker.complete_event.is_set():
                    woke = await self._wait_first(
                        tracker, tracker.complete_event, self._remaining(deadline)
                    )
                    if woke == "reconnected":
                        break
                if not tracker.complete_event.is_set():
                    continue
                return (
                    "ok" if tracker.status == "ok" else "error",
                    tracker.yielded,
                    tracker.get_response(),
                )
            ended = self._outcome_ended(outcome)
            if ended is None and tracker.complete_event.is_set():
                # Its events say it ended, the gateway's record does not (yet).
                unconfirmed += 1
                if unconfirmed > 1:
                    return (
                        "ok" if tracker.status == "ok" else "error",
                        tracker.yielded,
                        tracker.get_response(),
                    )
            if ended is None:
                # Still running. agent.wait normally blocks for the whole
                # wait; never spin on a gateway that answers at once.
                if loop.time() - asked_at < 1.0:
                    await asyncio.sleep(self._agent_wait_pause)
                continue
            if ended == "error" and isinstance(outcome.get("error"), str):
                tracker.summary = outcome["error"]
            return (
                ended,
                outcome.get("yielded") is True or tracker.yielded,
                self._outcome_text(outcome) or tracker.get_response(),
            )

    def _live_origins(self) -> list[AgentRun]:
        """Return the followed runs that are in flight or await a follow-up.

        A run that ended without yielding is dropped. So is a yielded run
        nobody collected within the background budget (its consumer failed
        before ``wait_run``), so it cannot claim an unrelated run later.
        """
        cutoff = time.monotonic() - BACKGROUND_MAX_SECONDS
        self._follow_origins = [
            run
            for run in self._follow_origins
            if run.run_id in self._agent_runs
            or (run.yielded and run.yielded_at >= cutoff)
        ]
        if not self._follow_origins:
            self._candidates.clear()
        return self._follow_origins

    def _waiting_for_follow_up(self) -> bool:
        """Return whether a yielded run of ours still awaits its answer."""
        return any(run.yielded for run in self._live_origins())

    def _forget_run(self, agent_run: AgentRun) -> None:
        """Stop tracking a run and everything followed for it."""
        self._agent_runs.pop(agent_run.run_id, None)
        for tracker in agent_run.chain:
            self._agent_runs.pop(tracker.run_id, None)
        if agent_run in self._follow_origins:
            self._follow_origins.remove(agent_run)
        self._live_origins()

    def _mark_yielded(self, agent_run: AgentRun) -> None:
        """Note that a run ended by yielding to a subagent."""
        if agent_run.yielded:
            return
        agent_run.yielded = True
        agent_run.yielded_at = time.monotonic()
        agent_run.yield_index = len(agent_run.session_log)
        agent_run.changed.set()

    @staticmethod
    def _same_session(event_key: Any, session_key: str | None) -> bool:
        """Return whether an event's session is the one a run was sent to."""
        if not isinstance(event_key, str) or not event_key or not session_key:
            return False
        if event_key == session_key:
            return True
        # An unscoped key ("main") is reported with its agent ("agent:x:main").
        return not session_key.startswith("agent:") and event_key.endswith(
            f":{session_key}"
        )

    def _log_other_run(self, run_id: str, payload: dict[str, Any]) -> None:
        """Record another run's start or end for the runs being followed."""
        data = payload.get("data")
        if payload.get("stream") != "lifecycle" or not isinstance(data, dict):
            return
        phase = data.get("phase")
        kind = (
            "start"
            if phase == "start"
            else "end" if phase in ("end", "error") else None
        )
        if kind is None:
            return
        for origin in self._live_origins():
            same = self._same_session(payload.get("sessionKey"), origin.session_key)
            if not same:
                if kind == "end":
                    if len(origin.other_ends) >= 2048:
                        origin.other_ends.pop(next(iter(origin.other_ends)))
                    origin.other_ends.setdefault(run_id, len(origin.session_log))
                    origin.changed.set()
                continue
            if len(origin.session_log) >= 512:
                _LOGGER.warning(
                    "Too many runs in the session while waiting for the "
                    "follow-up of run %s",
                    origin.run_id,
                )
                continue
            origin.session_log.append((kind, run_id))
            origin.changed.set()
            if kind == "start" and run_id not in self._candidates:
                if len(self._candidates) >= 8:
                    self._candidates.pop(next(iter(self._candidates)))
                candidate = AgentRun(run_id)
                candidate.session_key = origin.session_key
                self._candidates[run_id] = candidate

    def _handle_final_response(self, message: dict[str, Any]) -> None:
        """Read the subagents a run started from its final ``agent`` response."""
        payload = message.get("payload")
        if message.get("ok") is not True or not isinstance(payload, dict):
            return
        run_id = payload.get("runId")
        origin = next(
            (run for run in self._live_origins() if run.run_id == run_id), None
        )
        result = payload.get("result")
        if origin is None or not isinstance(result, dict):
            return
        spawns = result.get("acceptedSessionSpawns")
        origin.children = {
            spawn["runId"]
            for spawn in (spawns if isinstance(spawns, list) else [])
            if isinstance(spawn, dict)
            and isinstance(spawn.get("runId"), str)
            and spawn.get("expectsCompletionMessage") is True
        }
        _LOGGER.debug(
            "Run %s reported %d subagent(s) owing a completion",
            run_id,
            len(origin.children),
        )
        origin.changed.set()

    async def stream_run(self, agent_run: AgentRun) -> AsyncIterator[str]:
        """Consume an already-started run: yield chunks, raise on failure.

        Exactly one consumer per run — this owns cleanup of the run tracker.

        Raises:
            GatewayTimeoutError: If the per-chunk timeout expires
            AgentExecutionError: If agent execution fails
        """
        try:
            async for chunk in agent_run.iter_stream(self._timeout):
                yield chunk

            if agent_run.status == "ok":
                return

            if agent_run.status == "error":
                raise AgentExecutionError(
                    f"Agent execution failed: {agent_run.summary}"
                )

            raise AgentExecutionError(
                f"Unknown agent status: {agent_run.status}"
            )

        finally:
            self._agent_runs.pop(agent_run.run_id, None)

    async def stream_run_until_quiet(
        self, agent_run: AgentRun, quiet_after: float
    ) -> AsyncIterator[str]:
        """Like ``stream_run``, but stop if the run goes quiet.

        If no new chunk arrives for ``quiet_after`` seconds - typically a
        tool call that takes a while - raise ``AgentRunQuiet`` and leave the
        run tracked, so the caller can finish it with ``wait_run`` (which then
        owns cleanup). Otherwise this owns cleanup, exactly like
        ``stream_run``.

        Raises:
            AgentRunQuiet: If the run produces nothing for ``quiet_after``
            AgentExecutionError: If agent execution fails
        """
        quiet = False
        try:
            while True:
                try:
                    chunk = await agent_run.get_chunk(quiet_after)
                except asyncio.TimeoutError as err:
                    quiet = True
                    raise AgentRunQuiet(agent_run) from err
                if chunk is None:
                    break
                yield chunk

            if agent_run.status == "ok":
                return
            if agent_run.status == "error":
                raise AgentExecutionError(
                    f"Agent execution failed: {agent_run.summary}"
                )
            raise AgentExecutionError(
                f"Unknown agent status: {agent_run.status}"
            )

        finally:
            if not quiet:
                self._agent_runs.pop(agent_run.run_id, None)

    async def stream_agent_request(
        self, message: str, idempotency_key: str | None = None
    ) -> AsyncIterator[str]:
        """
        Send agent request and stream response chunks.

        Args:
            message: User message to send to agent
            idempotency_key: Optional idempotency key for safe retries

        Yields:
            Text chunks from the agent response

        Raises:
            GatewayTimeoutError: If request times out
            AgentExecutionError: If agent execution fails
        """
        try:
            agent_run = await self.begin_agent_run(message, idempotency_key)

            async for chunk in self.stream_run(agent_run):
                yield chunk

        except (GatewayConnectionError, GatewayTimeoutError):
            raise

        except AgentExecutionError:
            raise

        except Exception as err:
            _LOGGER.error(
                "Error in streaming agent request: %s", err, exc_info=True
            )
            raise AgentExecutionError(str(err)) from err

    @staticmethod
    def _buffer_agent_payload(agent_run: AgentRun, payload: dict[str, Any]) -> None:
        """Buffer assistant text from a Gateway agent payload."""
        data = payload.get("data", {})
        if not isinstance(data, dict):
            data = {}

        item_id = data.get("itemId") if isinstance(data.get("itemId"), str) else None

        output = payload.get("output")
        if not output and "text" in data:
            output = data.get("text")
            if output and item_id:
                agent_run._text_item_id = item_id
        if (
            not output
            and isinstance(data.get("delta"), str)
            and payload.get("stream") in (None, "assistant")
        ):
            # Delta-only assistant event (snapshot omitted after the first).
            agent_run.add_delta(data["delta"], item_id)
            return
        if not output:
            result = payload.get("result")
            if isinstance(result, dict):
                for item in result.get("payloads", []):
                    if isinstance(item, dict) and item.get("text"):
                        output = item["text"]
                        break

        if output:
            agent_run.add_output(output)

    @staticmethod
    def _is_run_lifecycle_event(
        stream: str | None, data: dict[str, Any]
    ) -> bool:
        """Return True if a terminal phase on this event describes the run.

        The gateway emits agent events on several streams (``lifecycle``,
        ``assistant``, ``item``, ``tool``, ``command_output``, ``patch``, ...).
        Only the ``lifecycle`` stream's terminal phases (``end``/``error``)
        describe the run as a whole; the per-item streams emit their own ``end``
        phases for individual tool/command items and must not complete the run.

        Older gateways may omit the ``stream`` field. In that case fall back to
        the itemId heuristic: per-item terminal events carry a ``data.itemId``
        while the run-level terminal event does not.
        """
        if stream:
            return stream == "lifecycle"
        return not data.get("itemId")

    def _handle_agent_event(self, event: dict[str, Any]) -> None:
        """Handle agent event and buffer output."""
        payload = event.get("payload", {})
        run_id = payload.get("runId")

        if not run_id:
            _LOGGER.warning("Agent event without runId")
            return

        agent_run = self._agent_runs.get(run_id)
        if not agent_run:
            # While one of our runs may yield, another run's start or end can
            # be its follow-up or its subagent finishing.
            self._log_other_run(run_id, payload)
            candidate = self._candidates.get(run_id)
            if candidate is not None:
                self._apply_agent_event(candidate, payload)
                return
        if not agent_run:
            # A fast agent may have already produced its answer before the
            # initial request ack reaches the client. Bound retained events
            # because other sessions may also emit messages concurrently.
            if self._pending_agent_starts:
                if run_id not in self._early_agent_events:
                    if len(self._early_agent_events) >= 16:
                        self._early_agent_events.pop(next(iter(self._early_agent_events)))
                    self._early_agent_events[run_id] = []
                pending = self._early_agent_events[run_id]
                if len(pending) >= 128:
                    pending.pop(0)
                pending.append(event)
                _LOGGER.debug("Buffered early agent event for run %s", run_id)
            else:
                _LOGGER.debug("Agent event for unknown run: %s", run_id)
            return

        # Keep the proactive suppression window fresh while one of our own runs
        # is active, so its session-message echo is not re-announced.
        self._last_local_turn = time.monotonic()
        self._apply_agent_event(agent_run, payload)

    def _apply_agent_event(
        self, agent_run: AgentRun, payload: dict[str, Any]
    ) -> None:
        """Buffer an event's text and note the run's completion."""
        run_id = agent_run.run_id
        # Log event details for debugging
        data = payload.get("data", {})
        stream = payload.get("stream")
        _LOGGER.debug(
            "Agent event for %s: stream=%s, status=%s, output=%s, summary=%s, "
            "data keys=%s",
            run_id,
            stream,
            payload.get("status"),
            "yes" if payload.get("output") else "no",
            "yes" if payload.get("summary") else "no",
            list(data.keys()) if data else "none",
        )

        self._buffer_agent_payload(agent_run, payload)

        # Determine completion. The gateway multiplexes several streams under
        # the single "agent" event; only the run-level "lifecycle" stream's
        # terminal phases describe the run itself, so a terminal phase only
        # completes the run when it belongs to that stream.
        status = payload.get("status")
        phase = data.get("phase")
        run_terminal = self._is_run_lifecycle_event(stream, data)

        if status in ("ok", "error"):
            # Legacy completion signalled by a top-level status field.
            summary = payload.get("summary")
            agent_run.set_complete(status, summary)
            _LOGGER.info("Agent run %s completed with status: %s", run_id, status)
        elif phase == "error" and run_terminal:
            # Failed run: complete with error status so the request fails fast
            # instead of waiting for the client timeout.
            summary = data.get("error") or data.get("stopReason")
            agent_run.set_complete("error", summary)
            _LOGGER.warning(
                "Agent run %s failed (phase: error): %s", run_id, summary
            )
        elif phase in ("end", "complete") and run_terminal:
            if data.get("yielded") is True:
                # Before completion, so a waiter that wakes sees the yield.
                self._mark_yielded(agent_run)
            agent_run.set_complete("ok", None)
            _LOGGER.info("Agent run %s completed (phase: %s)", run_id, phase)
        elif status:
            _LOGGER.debug("Agent run %s status: %s (not complete)", run_id, status)
        elif phase:
            _LOGGER.debug(
                "Agent run %s phase: %s (stream=%s, not run-terminal)",
                run_id,
                phase,
                stream,
            )

    @property
    def connect_snapshot(self) -> dict[str, Any]:
        """Return the snapshot received during the connect handshake."""
        return self._gateway.connect_snapshot

    @property
    def presence(self) -> dict[str, Any]:
        """Return the latest presence data."""
        return self._gateway.presence

    def _handle_presence_event(self, event: dict[str, Any]) -> None:
        """Handle presence event and update state."""
        payload = event.get("payload", {})
        if payload:
            if isinstance(payload, list):
                payload = {"clients": payload}
            self._gateway._presence = payload

    # --- Proactive voice -------------------------------------------------

    def set_proactive_handler(self, callback: Callable[[str], None]) -> None:
        """Enable proactive announcements and subscribe to session messages.

        Subscribes immediately if already connected; otherwise the connect
        hook re-issues the subscription on (re)connect.
        """
        self._proactive_callback = callback
        if self._gateway.connected:
            self._schedule_subscribe()

    def clear_proactive_handler(self) -> None:
        """Disable proactive announcements."""
        self._proactive_callback = None

    def _on_gateway_connected(self) -> None:
        """Re-issue the session subscription after every (re)connect."""
        if not self._agent_id:
            self._resolved_agent_id = None
        # Wake waiters: events may have been missed while disconnected.
        self._epoch += 1
        reconnected, self._reconnected = self._reconnected, asyncio.Event()
        reconnected.set()
        if self._proactive_callback is not None:
            self._schedule_subscribe()

    def _schedule_subscribe(self) -> None:
        asyncio.create_task(self._subscribe_session_messages())

    async def _subscribe_session_messages(self) -> None:
        """Subscribe to the watched session's message stream (operator.read)."""
        try:
            await self._ensure_agent_scope()
            await self._gateway.send_request(
                "sessions.messages.subscribe",
                {"key": self._effective_session_key},
                timeout=5.0,
            )
            _LOGGER.debug("Subscribed to configured session messages")
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Failed to subscribe to session messages: %s", err
            )

    @staticmethod
    def _extract_message_text(message: dict[str, Any]) -> str:
        """Extract plain text from a session.message payload's message."""
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif isinstance(part, str):
                    parts.append(part)
            return "".join(parts).strip()
        text = message.get("text")
        return text.strip() if isinstance(text, str) else ""

    def _handle_session_message(self, event: dict[str, Any]) -> None:
        """Announce agent-initiated assistant turns via the proactive callback.

        Skips the echo of the user's own conversation turns: any assistant
        message arriving close to local agent activity (see _last_local_turn)
        was already spoken through the normal conversation pipeline.
        """
        if self._proactive_callback is None:
            return
        payload = event.get("payload", {})
        message = payload.get("message") or {}
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return
        # A run we started (including one detached past the grace period) can
        # take arbitrarily long, so suppress while any local run is in flight,
        # plus a short tail after the last local activity to cover the gap
        # between run completion and its echo arriving.
        # A yielded run of ours is still in flight too: its follow-up is spoken
        # where the question was asked, not as a proactive message.
        if (
            self._agent_runs
            or self._waiting_for_follow_up()
            or time.monotonic() - self._last_local_turn < PROACTIVE_SUPPRESS_SECONDS
        ):
            _LOGGER.debug(
                "Suppressing session message near a local turn (run echo)"
            )
            return
        text = self._extract_message_text(message)
        if not text:
            return
        _LOGGER.debug("Proactive assistant message detected (%d chars)", len(text))
        try:
            self._proactive_callback(text)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Proactive callback failed")

    async def health(self) -> dict[str, Any]:
        """Get Gateway health status."""
        response = await self._gateway.send_request("health", timeout=5.0)
        return response.get("payload", {})

    async def status(self) -> dict[str, Any]:
        """Get Gateway status."""
        response = await self._gateway.send_request("status", timeout=5.0)
        return response.get("payload", {})
