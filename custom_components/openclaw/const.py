"""Constants for the OpenClaw integration."""

DOMAIN = "openclaw"

# Configuration defaults
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18789
DEFAULT_USE_SSL = False
DEFAULT_TIMEOUT = 300  # seconds
DEFAULT_SESSION_KEY = "main"  # Default direct-chat session
DEFAULT_MODEL = None
DEFAULT_THINKING = None
DEFAULT_STRIP_EMOJIS = True  # Strip emojis from TTS by default
DEFAULT_TTS_MAX_CHARS = 0  # 0 disables TTS trimming
# Stream replies into the HA ChatLog so TTS can start before the agent is
# done. Opt-in while it is new: off keeps the complete-reply path.
DEFAULT_STREAMING_ENABLED = False
DEFAULT_AGENT_ID = None  # Use gateway default agent

# Proactive voice: speak agent-initiated turns (cron/background/follow-ups) on a
# satellite. Opt-in so existing installs are unaffected.
DEFAULT_PROACTIVE_ENABLED = False
DEFAULT_PROACTIVE_MODE = "announce"
PROACTIVE_MODE_ANNOUNCE = "announce"
PROACTIVE_MODE_START_CONVERSATION = "start_conversation"
# Ignore session-message echoes of the user's own Q&A that land within this many
# seconds of local agent activity (the satellite already spoke those).
PROACTIVE_SUPPRESS_SECONDS = 15.0

# Background work: when a request produces no content within the grace period,
# speak a holding phrase, let the run finish detached, and announce the result
# on the originating satellite (fallback: the proactive satellite).
DEFAULT_BACKGROUND_ENABLED = True
DEFAULT_BACKGROUND_GRACE = 10  # seconds to wait for first content
DEFAULT_HOLDING_PHRASE = "On it — I'll let you know when it's done."
BACKGROUND_ERROR_PHRASE = "Sorry — that request ran into a problem."
# Spoken when a run completes without any reply text, instead of leaving
# Assist with an empty response.
EMPTY_REPLY_PHRASE = "I didn't get a reply from OpenClaw. Please try again."
BACKGROUND_TIMEOUT_PHRASE = (
    "That's taking longer than expected, so I've stopped waiting for it."
)
# Overall completion budget for a detached run. Deliberately decoupled from
# the (voice-tuned, often short) agent timeout: once deferred, a run only
# needs to finish eventually, not chunk regularly.
BACKGROUND_MAX_SECONDS = 3600.0

# Yielded runs. An agent that hands work to a subagent ends its turn without an
# answer (``sessions_yield``); the answer arrives as a separate follow-up run.
#
# The gateway's final response to the request lists the subagents it started,
# which is what identifies the follow-up. It normally arrives with the end of
# the run; wait this long for it before falling back to "the next run in the
# session" (gateways that do not report subagents).
YIELD_SPAWN_GRACE_SECONDS = 2.0
# How long one ``agent.wait`` call may block on the gateway.
AGENT_WAIT_MS = 25000
# After a reconnect, a reply found in the session history is used only if no
# run in the session reports within this time (it may still be in progress).
HISTORY_SETTLE_SECONDS = 15.0

# Configuration keys
CONF_HOST = "host"
CONF_PORT = "port"
CONF_TOKEN = "token"
CONF_USE_SSL = "use_ssl"
CONF_CLIENT_CERT = "client_cert"
CONF_CLIENT_KEY = "client_key"
CONF_TIMEOUT = "timeout"
CONF_SESSION_KEY = "session_key"
CONF_AGENT_ID = "agent_id"
CONF_MODEL = "model"
CONF_THINKING = "thinking"
CONF_STRIP_EMOJIS = "strip_emojis"
CONF_TTS_MAX_CHARS = "tts_max_chars"
CONF_STREAMING_ENABLED = "streaming_enabled"
CONF_PROACTIVE_ENABLED = "proactive_enabled"
CONF_PROACTIVE_SATELLITE = "proactive_satellite"
CONF_PROACTIVE_MODE = "proactive_mode"
CONF_BACKGROUND_ENABLED = "background_enabled"
CONF_BACKGROUND_GRACE = "background_grace"
CONF_HOLDING_PHRASE = "holding_phrase"
# Connection states
STATE_CONNECTED = "connected"
STATE_DISCONNECTED = "disconnected"
STATE_CONNECTING = "connecting"
STATE_ERROR = "error"

# Gateway protocol
# Advertise a range: keep min at 3 for backward compatibility with older
# gateways while supporting v4, which OpenClaw 2026.6+ requires (the gateway
# rejects clients whose maxProtocol < 4 with PROTOCOL_MISMATCH). The connect
# handshake and the "agent" RPC params this integration uses are unchanged
# between v3 and v4.
PROTOCOL_MIN_VERSION = 3
PROTOCOL_MAX_VERSION = 4

# Client identification
CLIENT_ID = "gateway-client"
CLIENT_DISPLAY_NAME = "Home Assistant OpenClaw"
CLIENT_VERSION = "1.0.0"
CLIENT_PLATFORM = "python"
CLIENT_MODE = "backend"

# Device authentication (OpenClaw 2026.2.13+)
DEVICE_ROLE = "operator"
DEVICE_SCOPES = ["operator.read", "operator.write"]
CHALLENGE_TIMEOUT = 2.0  # seconds to wait for connect.challenge before fallback

# Connection recovery
#
# A transient failure must never end the connection loop permanently, and it
# must not flood the log either: an early version retried a failing handshake
# every 5 s forever, which grew Home Assistant's log file until it filled the
# config volume. Transient failures therefore back off exponentially up to a
# ceiling; a successful handshake resets the counter.
RETRY_BASE_SECONDS = 5.0
RETRY_MAX_SECONDS = 60.0
# Clamp before exponentiation: 5 * 2 ** 1025 overflows a float before min()
# can apply the ceiling, and an OverflowError in the loop's exception handler
# would stop recovery without a fatal error.
MAX_BACKOFF_EXPONENT = 16

# Upper bound for waiting on a cancelled helper task during teardown. The tasks
# this integration runs stop immediately on cancellation, so this only guards
# against a task that ignores it: unload and reload must never hang on teardown.
TASK_STOP_TIMEOUT_SECONDS = 5.0

# An HTTP 401/403 on the WebSocket upgrade is not always a bad token: when a
# reverse proxy in front of the Gateway validates the bearer token itself, a
# Gateway or proxy restart can reject an otherwise valid identity for a few
# seconds while its configuration reloads. Retry those a bounded number of
# times, then report a real authentication failure that needs the user (or the
# reconnect service, once the proxy is back).
UPGRADE_AUTH_RETRY_ATTEMPTS = 4


def entry_unique_id(
    host: str, port: int, agent_id: str | None, session_key: str | None
) -> str:
    """Return a config entry's unique ID: one entry per gateway, agent and session.

    The default agent on the default session keeps the original ``host:port``
    form, so existing entries keep their ID and a second default entry for the
    same gateway is still rejected. A specific agent or session gets its own
    ID, so several agents on one gateway can each be a separate assistant.
    """
    base = f"{host}:{port}"
    agent = (agent_id or "").strip()
    session = (session_key or DEFAULT_SESSION_KEY).strip() or DEFAULT_SESSION_KEY
    if not agent and session == DEFAULT_SESSION_KEY:
        return base
    return f"{base}|agent={agent or 'default'}|session={session}"
