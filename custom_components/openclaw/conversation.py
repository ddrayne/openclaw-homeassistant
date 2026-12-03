"""Conversation entity for OpenClaw integration."""

import asyncio
import dataclasses
import logging
import re
from typing import Any, AsyncIterator

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    BACKGROUND_ERROR_PHRASE,
    BACKGROUND_MAX_SECONDS,
    BACKGROUND_TIMEOUT_PHRASE,
    EMPTY_REPLY_PHRASE,
    CONF_BACKGROUND_ENABLED,
    CONF_BACKGROUND_GRACE,
    CONF_HOLDING_PHRASE,
    CONF_PROACTIVE_ENABLED,
    CONF_PROACTIVE_MODE,
    CONF_PROACTIVE_SATELLITE,
    CONF_STREAMING_ENABLED,
    CONF_STRIP_EMOJIS,
    CONF_TTS_MAX_CHARS,
    DEFAULT_BACKGROUND_ENABLED,
    DEFAULT_BACKGROUND_GRACE,
    DEFAULT_HOLDING_PHRASE,
    DEFAULT_PROACTIVE_ENABLED,
    DEFAULT_PROACTIVE_MODE,
    DEFAULT_STREAMING_ENABLED,
    DEFAULT_STRIP_EMOJIS,
    DEFAULT_TTS_MAX_CHARS,
    DOMAIN,
    PROACTIVE_MODE_START_CONVERSATION,
)
from .exceptions import (
    AgentExecutionError,
    GatewayAuthenticationError,
    GatewayConnectionError,
    GatewayTimeoutError,
)
from .gateway_client import AgentRun, AgentRunQuiet, OpenClawGatewayClient
from .phrases import holding_phrase as _holding_phrase, phrase

_LOGGER = logging.getLogger(__name__)

# Emoji pattern for removal from TTS.
#
# Only emoji blocks are listed. An earlier pattern used the range
# U+24C2-U+1F251, which also covers every CJK ideograph, kana and Hangul
# syllable, so Chinese, Japanese and Korean replies were stripped to nothing
# and Assist showed an empty response.
_EMOJI_CHARS = (
    "\U0001F000-\U0001FAFF"  # pictographs, emoticons, transport, flags, ...
    "\u2600-\u27BF"  # miscellaneous symbols and dingbats
    "\u231A\u231B\u2328\u23CF\u23E9-\u23F3\u23F8-\u23FA"  # watch, hourglass, media
    "\u2B05-\u2B07\u2B1B\u2B1C\u2B50\u2B55"  # arrows, squares, star, circle
    "\uFE0F\u20E3"  # emoji variation selector, keycap
    "\U000E0020-\U000E007F"  # tag characters (regional flags)
)
# A zero-width joiner is only removed between emoji: on its own it shapes
# text in scripts such as Persian and Sinhala.
EMOJI_PATTERN = re.compile(
    f"[{_EMOJI_CHARS}]+(?:\u200D[{_EMOJI_CHARS}]+)*",
    flags=re.UNICODE,
)


def strip_emojis(text: str) -> str:
    """Remove emojis from text for TTS."""
    return EMOJI_PATTERN.sub("", text).strip()


def trim_tts_text(text: str, max_chars: int) -> str:
    """Trim TTS text to a max character limit."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


# "?" as written in Latin scripts, Chinese/Japanese (full-width) and Arabic.
_QUESTION_MARKS = ("?", "\uFF1F", "\u061F")


def response_expects_followup(text: str) -> bool:
    """Return True if the response looks like it asks a follow-up question.

    Keeps the satellite mic open so the user can reply without re-triggering
    the wake word. We treat any question mark in the reply as a follow-up cue,
    including the full-width one used in Chinese and Japanese and the Arabic
    one.
    """
    return any(mark in (text or "") for mark in _QUESTION_MARKS)


# A sentence end. Western punctuation counts only when followed by whitespace
# or the end of the text, so the dot in "1.9" is not an end. Chinese and
# Japanese punctuation (\u3002 \uFF01 \uFF1F), the Devanagari danda and the
# Arabic question mark are not followed by a space, so they count wherever
# they appear. Closing quotes or brackets may follow either kind.
_CLOSERS = "[\"'\u201d\u2019)\\]\u300d\u300f\uff09]*"
_SENTENCE_END = re.compile(
    rf"[.!?\u2026]{_CLOSERS}(?=\s|$)|[\u3002\uFF01\uFF1F\u0964\u061F]{_CLOSERS}"
)


def _holding_line(said: str, fallback: str) -> str:
    """Return what the agent has said, up to its last complete sentence.

    Used as the holding line when a run goes quiet after it started replying,
    so the agent's own words ("Let me go through your inbox.") replace the
    canned phrase. Falls back to the configured phrase until the agent has
    finished a sentence, so the turn never ends mid-word.
    """
    text = said.strip()
    ends = [match.end() for match in _SENTENCE_END.finditer(text)]
    return text[: ends[-1]] if ends else fallback


def _ends_sentence(text: str) -> bool:
    """Return whether the text ends on a complete sentence."""
    stripped = text.rstrip()
    return bool(stripped) and any(
        match.end() == len(stripped) for match in _SENTENCE_END.finditer(stripped)
    )


def _without_prefix(text: str, prefix: str) -> str:
    """Drop what was already spoken from the start of the final answer."""
    spoken = prefix.strip()
    if spoken and text.lstrip().startswith(spoken):
        return text.lstrip()[len(spoken):].strip()
    return text


@dataclasses.dataclass
class _Deferral:
    """Whether an inline reply went quiet, and what was said before that."""

    quiet: bool = False
    said: str = ""


def _reply_or_fallback(text: str | None, language: object = None) -> str:
    """Return the agent's reply, or a spoken fallback if it is empty.

    A run that completes without any text would otherwise leave Assist with an
    empty response (shown as "..." with nothing spoken).
    """
    if text and text.strip():
        return text
    _LOGGER.warning(
        "OpenClaw finished without any reply text. Enable debug logging for "
        "custom_components.openclaw to see the agent events it sent"
    )
    return phrase("empty_reply", language)


def _set_continue_conversation(
    result: conversation.ConversationResult, value: bool
) -> None:
    """Best-effort set of continue_conversation on HA versions that support it.

    Some HA versions expose ConversationResult as a frozen dataclass; tolerate
    both the "attribute not supported" and "frozen instance" cases as no-ops.
    """
    try:
        result.continue_conversation = value
    except (AttributeError, dataclasses.FrozenInstanceError):
        pass


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up OpenClaw conversation entity."""
    gateway_client: OpenClawGatewayClient = hass.data[DOMAIN][config_entry.entry_id]

    async_add_entities([OpenClawConversationEntity(config_entry, gateway_client)])


class OpenClawConversationEntity(conversation.ConversationEntity):
    """OpenClaw conversation entity."""

    _attr_has_entity_name = True
    _attr_name = "OpenClaw"
    _attr_supported_languages = "*"
    _attr_supports_streaming = False

    def __init__(
        self, config_entry: ConfigEntry, gateway_client: OpenClawGatewayClient
    ) -> None:
        """Initialize the conversation entity."""
        self._config_entry = config_entry
        self._gateway_client = gateway_client
        self._attr_unique_id = config_entry.entry_id
        self._attr_supports_streaming = self._streaming_active()
        # Runs detached past the grace period, reporting back via announce.
        self._background_tasks: set[asyncio.Task] = set()

    async def async_added_to_hass(self) -> None:
        """Register the proactive-voice handler when enabled."""
        await super().async_added_to_hass()
        config = {**self._config_entry.data, **self._config_entry.options}
        if config.get(CONF_PROACTIVE_ENABLED, DEFAULT_PROACTIVE_ENABLED):
            self._gateway_client.set_proactive_handler(
                self._on_proactive_message
            )

    async def async_will_remove_from_hass(self) -> None:
        """Stop receiving proactive announcements and drop background runs."""
        self._gateway_client.clear_proactive_handler()
        for task in self._background_tasks:
            task.cancel()
        self._background_tasks.clear()
        await super().async_will_remove_from_hass()

    def _on_proactive_message(self, text: str) -> None:
        """Schedule a satellite announcement (called from the event loop)."""
        self.hass.async_create_task(self._async_announce(text))

    async def _async_announce(
        self, text: str, satellite: str | None = None
    ) -> None:
        """Speak an agent-initiated message on a satellite.

        Defaults to the configured proactive satellite; background reports
        pass the originating satellite explicitly.
        """
        config = {**self._config_entry.data, **self._config_entry.options}
        if satellite is None:
            satellite = config.get(CONF_PROACTIVE_SATELLITE)
        if not satellite:
            _LOGGER.warning(
                "Proactive voice enabled but no satellite configured"
            )
            return

        speech = text
        if config.get(CONF_STRIP_EMOJIS, DEFAULT_STRIP_EMOJIS):
            speech = strip_emojis(speech)
        speech = trim_tts_text(
            speech, config.get(CONF_TTS_MAX_CHARS, DEFAULT_TTS_MAX_CHARS)
        )
        if not speech.strip():
            return

        mode = config.get(CONF_PROACTIVE_MODE, DEFAULT_PROACTIVE_MODE)
        if mode == PROACTIVE_MODE_START_CONVERSATION:
            service, key = "start_conversation", "start_message"
        else:
            service, key = "announce", "message"

        try:
            # blocking=True so failures surface here and can be handled, rather
            # than HA core logging an unhandled "Error executing service".
            await self.hass.services.async_call(
                "assist_satellite",
                service,
                {"entity_id": satellite, key: speech},
                blocking=True,
            )
        except HomeAssistantError as err:
            # Satellite offline/busy or a transport reset are expected
            # operational conditions; log cleanly without a traceback.
            _LOGGER.warning(
                "Could not announce proactive message on %s: %s",
                satellite,
                err,
            )
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception(
                "Unexpected error announcing proactive message on %s", satellite
            )

    @staticmethod
    def _supports_streaming_result() -> bool:
        """Return whether HA supports streaming via ChatLog deltas.

        HA streams LLM output into TTS through
        ChatLog.async_add_delta_content_stream (2025.6+); there is no
        streaming ConversationResult API.
        """
        chat_log_cls = getattr(conversation, "ChatLog", None)
        return hasattr(chat_log_cls, "async_add_delta_content_stream") and hasattr(
            conversation, "async_get_result_from_chat_log"
        )

    def _streaming_active(self) -> bool:
        """Return whether replies should stream into the ChatLog.

        Streaming is opt-in (``streaming_enabled``), needs HA's ChatLog delta
        API, and is skipped while TTS trimming is on because trimming needs
        the complete text.
        """
        config = {**self._config_entry.data, **self._config_entry.options}
        return (
            bool(config.get(CONF_STREAMING_ENABLED, DEFAULT_STREAMING_ENABLED))
            and config.get(CONF_TTS_MAX_CHARS, DEFAULT_TTS_MAX_CHARS) == 0
            and self._supports_streaming_result()
        )

    @property
    def device_info(self) -> dict[str, Any]:
        """Return device info for the gateway."""
        return {
            "identifiers": {(DOMAIN, self._config_entry.entry_id)},
            "name": "OpenClaw Gateway",
            "manufacturer": "OpenClaw",
            "model": "Gateway",
        }

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra attributes for diagnostics."""
        data = {**self._config_entry.data, **self._config_entry.options}
        return {
            "host": data.get("host"),
            "port": data.get("port"),
            "use_ssl": data.get("use_ssl"),
            "session_key": self._gateway_client.session_key,
            "agent_id": self._gateway_client.agent_id,
            "model": self._gateway_client.model,
            "thinking": self._gateway_client.thinking,
            "strip_emojis": data.get(CONF_STRIP_EMOJIS, DEFAULT_STRIP_EMOJIS),
            "tts_max_chars": data.get(CONF_TTS_MAX_CHARS, DEFAULT_TTS_MAX_CHARS),
            "streaming_enabled": data.get(
                CONF_STREAMING_ENABLED, DEFAULT_STREAMING_ENABLED
            ),
            "proactive_enabled": data.get(
                CONF_PROACTIVE_ENABLED, DEFAULT_PROACTIVE_ENABLED
            ),
            "proactive_satellite": data.get(CONF_PROACTIVE_SATELLITE),
            "proactive_mode": data.get(
                CONF_PROACTIVE_MODE, DEFAULT_PROACTIVE_MODE
            ),
        }

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self._gateway_client.connected

    @property
    def supported_languages(self) -> list[str] | str:
        """Return supported languages."""
        return "*"

    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Handle user message."""
        _LOGGER.debug(
            "Processing message (%d characters; conversation_id: %s)",
            len(user_input.text),
            user_input.conversation_id,
        )

        # Extract user message
        user_message = user_input.text

        try:
            config = {**self._config_entry.data, **self._config_entry.options}
            if config.get(CONF_BACKGROUND_ENABLED, DEFAULT_BACKGROUND_ENABLED):
                return await self._handle_with_grace(
                    user_input, chat_log, user_message, config
                )

            streaming_result = await self._build_streaming_result(
                user_input, chat_log, user_message
            )
            if streaming_result is not None:
                return streaming_result

            response_text = await self._gateway_client.send_agent_request(
                user_message
            )
            return self._build_plain_result(
                user_input, chat_log, _reply_or_fallback(response_text, user_input.language)
            )

        except GatewayAuthenticationError as err:
            _LOGGER.error("Gateway authentication error: %s", err)
            return self._create_error_result(
                user_input,
                phrase("auth", user_input.language),
                chat_log,
            )

        except GatewayConnectionError as err:
            _LOGGER.error("Gateway connection error: %s", err)
            return self._create_error_result(
                user_input,
                phrase("connection", user_input.language),
                chat_log,
            )

        except GatewayTimeoutError as err:
            _LOGGER.warning("Gateway timeout: %s", err)
            return self._create_error_result(
                user_input,
                phrase("timeout", user_input.language),
                chat_log,
            )

        except AgentExecutionError as err:
            _LOGGER.error("Agent execution error: %s", err)
            return self._create_error_result(
                user_input,
                phrase("agent_error", user_input.language),
                chat_log,
            )

        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected error in message handling")
            return self._create_error_result(
                user_input,
                phrase("unexpected", user_input.language),
                chat_log,
            )

    def _build_plain_result(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        response_text: str,
        expects_followup: bool | None = None,
    ) -> conversation.ConversationResult:
        """Build a completed (non-streaming) conversation result.

        ``expects_followup`` overrides the question heuristic; a deferred turn
        passes False so the satellite does not reopen the mic while the run
        is still working in the background.
        """
        intent_response = intent.IntentResponse(language=user_input.language)
        self._finalize_response(
            user_input, chat_log, response_text, intent_response
        )
        result = conversation.ConversationResult(
            response=intent_response,
            conversation_id=user_input.conversation_id,
        )
        if expects_followup is None:
            expects_followup = response_expects_followup(response_text)
        _set_continue_conversation(result, expects_followup)
        return result

    async def _handle_with_grace(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        user_message: str,
        config: dict[str, Any],
    ) -> conversation.ConversationResult:
        """Race the agent run against the grace period.

        A run that says nothing within the grace period is detached to a
        background task that announces its result when it finishes, after the
        configured holding phrase. A run that starts replying is answered
        inline - unless it then goes quiet for the grace period (typically a
        slow tool call): the turn ends with what the agent has said so far as
        the holding line, and the rest is announced when it finishes.
        """
        grace = config.get(CONF_BACKGROUND_GRACE, DEFAULT_BACKGROUND_GRACE)
        holding_phrase = _holding_phrase(config, user_input.language)
        agent_run = await self._gateway_client.begin_agent_run(
            user_message, follow_yield=True
        )

        try:
            first_chunk = await agent_run.get_chunk(grace)
        except asyncio.TimeoutError:
            return self._defer_to_background(
                user_input, chat_log, agent_run, config
            )
        if first_chunk is None and agent_run.yielded:
            # The agent handed the work to a subagent without saying anything:
            # the answer comes as a follow-up run, announced when it arrives.
            return self._defer_to_background(
                user_input, chat_log, agent_run, config
            )

        deferral = _Deferral()
        streaming_result = await self._build_streaming_result(
            user_input,
            chat_log,
            user_message,
            chunk_source=self._resume_until_quiet(
                agent_run, first_chunk, grace, deferral, holding_phrase
            ),
            deferral=deferral,
        )
        if streaming_result is not None:
            if deferral.quiet or agent_run.yielded:
                # Quiet: the run is still working. Yielded: it ended, and its
                # answer comes as a follow-up run. Either way, announce it.
                self._detach_run(agent_run, user_input, already_said=deferral.said)
            return streaming_result

        # No streaming: drain until the run ends or goes quiet.
        chunks: list[str] = []
        async for chunk in self._resume_until_quiet(
            agent_run, first_chunk, grace, deferral
        ):
            chunks.append(chunk)
        if deferral.quiet:
            holding_line = _holding_line(deferral.said, holding_phrase)
            _LOGGER.debug(
                "Run %s went quiet after replying; finishing in background",
                agent_run.run_id,
            )
            self._detach_run(
                agent_run,
                user_input,
                already_said=holding_line if holding_line != holding_phrase else "",
            )
            return self._build_plain_result(
                user_input, chat_log, holding_line, expects_followup=False
            )
        response_text = agent_run.get_response() or "".join(chunks)
        if agent_run.yielded:
            # What the agent said before yielding is the holding line; the
            # answer comes as a follow-up run and is announced when it arrives.
            self._detach_run(agent_run, user_input, already_said=response_text)
            return self._build_plain_result(
                user_input,
                chat_log,
                response_text if response_text.strip() else holding_phrase,
                expects_followup=False,
            )
        return self._build_plain_result(
            user_input, chat_log, _reply_or_fallback(response_text, user_input.language)
        )

    async def _resume_until_quiet(
        self,
        agent_run: AgentRun,
        first_chunk: str | None,
        quiet_after: float,
        deferral: _Deferral,
        finish_with: str | None = None,
    ) -> AsyncIterator[str]:
        """Re-yield the peeked first chunk, then the run until it ends or goes quiet.

        On going quiet, set ``deferral.quiet`` and stop; the caller detaches
        the run. Streamed text cannot be taken back, so when ``finish_with``
        is given and the agent stopped mid-sentence, it is added as its own
        paragraph so the turn does not end on a fragment.
        """
        if first_chunk:
            deferral.said += first_chunk
            yield first_chunk
        try:
            async for chunk in self._gateway_client.stream_run_until_quiet(
                agent_run, quiet_after
            ):
                deferral.said += chunk
                yield chunk
        except AgentRunQuiet:
            deferral.quiet = True
            if finish_with and not _ends_sentence(deferral.said):
                yield ("\n\n" if deferral.said.strip() else "") + finish_with

    def _defer_to_background(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        agent_run: AgentRun,
        config: dict[str, Any],
    ) -> conversation.ConversationResult:
        """End the turn with a holding phrase; report back when the run ends."""
        _LOGGER.debug(
            "Run %s silent past grace period; deferring to background",
            agent_run.run_id,
        )
        self._detach_run(agent_run, user_input)
        holding_phrase = _holding_phrase(config, user_input.language)
        return self._build_plain_result(
            user_input, chat_log, holding_phrase, expects_followup=False
        )

    def _detach_run(
        self,
        agent_run: AgentRun,
        user_input: conversation.ConversationInput,
        already_said: str = "",
    ) -> None:
        """Finish the run in the background and announce its result."""
        report = self._background_report(
            agent_run,
            getattr(user_input, "device_id", None),
            already_said,
            getattr(user_input, "language", None),
        )
        create_background_task = getattr(
            self.hass, "async_create_background_task", None
        )
        if create_background_task is not None:
            task = create_background_task(
                report, name=f"openclaw_background_{agent_run.run_id}"
            )
        else:
            # Older HA cores predate background tasks; a plain task still
            # completes the report, it just isn't shielded from shutdown.
            task = self.hass.async_create_task(report)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _background_report(
        self,
        agent_run: AgentRun,
        device_id: str | None,
        already_said: str = "",
        language: object = None,
    ) -> None:
        """Await a detached run and announce its result on a satellite.

        ``already_said`` is what the turn already spoke before the run was
        detached; it is left out of the announcement when the final answer
        starts with it.
        """
        try:
            # Overall completion budget, deliberately independent of the
            # voice-tuned agent timeout — a short one must not strangle a
            # deferred run (the whole point of deferring is "take your time").
            text = await self._gateway_client.wait_run(
                agent_run, BACKGROUND_MAX_SECONDS
            )
            text = _without_prefix(text, already_said)
        except GatewayTimeoutError:
            _LOGGER.warning(
                "Background run %s did not finish within %ss",
                agent_run.run_id,
                BACKGROUND_MAX_SECONDS,
            )
            text = phrase("background_timeout", language)
        except asyncio.CancelledError:
            raise
        except AgentExecutionError as err:
            _LOGGER.error("Background run %s failed: %s", agent_run.run_id, err)
            text = phrase("background_error", language)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected error in background run %s", agent_run.run_id)
            text = phrase("background_error", language)

        if not text:
            _LOGGER.debug(
                "Background run %s finished with no text to announce",
                agent_run.run_id,
            )
            return

        satellite = self._resolve_report_satellite(device_id)
        if not satellite:
            _LOGGER.warning(
                "Background run %s finished but no satellite to announce on "
                "(no assist_satellite on the originating device and no "
                "proactive satellite configured)",
                agent_run.run_id,
            )
            return
        await self._async_announce(text, satellite=satellite)

    def _resolve_report_satellite(self, device_id: str | None) -> str | None:
        """Pick the satellite to report on: origin device, else proactive."""
        if device_id:
            try:
                registry = er.async_get(self.hass)
                for entry in er.async_entries_for_device(registry, device_id):
                    if entry.domain == "assist_satellite":
                        return entry.entity_id
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug(
                    "Could not resolve satellite for device %s",
                    device_id,
                    exc_info=True,
                )
        config = {**self._config_entry.data, **self._config_entry.options}
        return config.get(CONF_PROACTIVE_SATELLITE)

    async def _build_streaming_result(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        user_message: str,
        chunk_source: AsyncIterator[str] | None = None,
        deferral: _Deferral | None = None,
    ) -> conversation.ConversationResult | None:
        """Stream the reply into the chat log so HA can start TTS early.

        Returns None when streaming is off, unavailable, or TTS trimming is
        on (see ``_streaming_active``), so callers fall back to a plain result.
        """
        if not self._streaming_active():
            return None
        config = {**self._config_entry.data, **self._config_entry.options}

        if chunk_source is None:
            chunk_source = self._gateway_client.stream_agent_request(
                user_message
            )
        response_text = ""
        async for content in chat_log.async_add_delta_content_stream(
            user_input.agent_id,
            self._stream_deltas(
                chunk_source,
                config.get(CONF_STRIP_EMOJIS, DEFAULT_STRIP_EMOJIS),
                user_input.language,
            ),
        ):
            if isinstance(content, conversation.AssistantContent):
                response_text = content.content or ""

        result = conversation.async_get_result_from_chat_log(user_input, chat_log)
        deferred = deferral is not None and deferral.quiet
        _set_continue_conversation(
            result, response_expects_followup(response_text) and not deferred
        )
        return result

    async def _stream_deltas(
        self,
        chunk_source: AsyncIterator[str],
        should_strip: bool,
        language: object = None,
    ) -> AsyncIterator[dict[str, str]]:
        """Translate Gateway chunks into ChatLog assistant deltas."""
        yield {"role": "assistant"}
        had_content = False
        had_raw_content = False
        try:
            async for chunk in chunk_source:
                if chunk and chunk.strip():
                    had_raw_content = True
                if chunk and should_strip:
                    # No .strip(): whitespace between chunks must survive.
                    chunk = EMOJI_PATTERN.sub("", chunk)
                if chunk:
                    had_content = True
                    yield {"content": chunk}
        except GatewayAuthenticationError as err:
            _LOGGER.error("Gateway authentication error: %s", err)
            if not had_content:
                yield {"content": phrase("auth", language)}
        except GatewayConnectionError as err:
            _LOGGER.error("Gateway connection error: %s", err)
            if not had_content:
                yield {"content": phrase("connection", language)}
        except GatewayTimeoutError as err:
            _LOGGER.warning("Gateway timeout: %s", err)
            if not had_content:
                yield {"content": phrase("timeout", language)}
        except AgentExecutionError as err:
            _LOGGER.error("Agent execution error: %s", err)
            if not had_content:
                yield {"content": phrase("agent_error", language)}
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected error in streaming response")
            if not had_content:
                yield {"content": phrase("unexpected", language)}
        else:
            if not had_raw_content:
                yield {"content": _reply_or_fallback("", language)}

    def _finalize_response(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        response_text: str,
        intent_response: intent.IntentResponse,
    ) -> None:
        """Add response to chat log and set TTS speech."""
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(
                agent_id=user_input.agent_id,
                content=response_text,
            )
        )

        config = {**self._config_entry.data, **self._config_entry.options}
        should_strip = config.get(CONF_STRIP_EMOJIS, DEFAULT_STRIP_EMOJIS)
        speech_text = (
            strip_emojis(response_text) if should_strip else response_text
        )
        # Never hand Home Assistant an empty spoken response for a reply that
        # had content (an emoji-only reply): Assist shows that as "...".
        speech_text = speech_text or response_text
        max_chars = config.get(CONF_TTS_MAX_CHARS, DEFAULT_TTS_MAX_CHARS)
        speech_text = trim_tts_text(speech_text, max_chars)
        intent_response.async_set_speech(speech_text)

    def _create_error_result(
        self,
        user_input: conversation.ConversationInput,
        message: str,
        chat_log: conversation.ChatLog | None = None,
    ) -> conversation.ConversationResult:
        """Create an error result."""
        if chat_log is not None:
            chat_log.async_add_assistant_content_without_tools(
                conversation.AssistantContent(
                    agent_id=user_input.agent_id,
                    content=message,
                )
            )
        intent_response = intent.IntentResponse(language=user_input.language)
        intent_response.async_set_speech(message)
        return conversation.ConversationResult(
            response=intent_response,
            conversation_id=user_input.conversation_id,
        )
