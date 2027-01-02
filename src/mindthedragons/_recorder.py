# The Mind the Dragons Hatchling for Python: the recorder.
#
# It keeps the facts of finished tool calls in a list in memory and sends them afterwards, on a
# thread of its own. Rules this file must keep:
#   - It never slows or breaks a tool call. record() only adds to a list in memory. Sending
#     happens on another thread and gives up after a short time. Neither one ever raises.
#   - By default it sends no value an agent sent, and it never sends what a tool sent back. There
#     is one exception, and it is off until the customer turns it on in the Mind the Dragons app,
#     for one tool and one input: the value of that input is then sent, either on every call or
#     only when a call was rejected because of it. The ingest service says what is turned on in
#     its answer to each batch. Such a value goes through safe_value() first, which leaves out
#     secrets. With never_send_values the customer's own code rules it out, whatever the app says.
#   - The name of an input is sent only when that name is in the tool's own definition.
#   - An ID the customer's code gives for a call (its user, its account, or an ID of the
#     customer's own naming) is scrambled here, with a secret that is on this server, before it is
#     sent. The ID itself is sent only for an ID the customer turned on in the Mind the Dragons
#     app, only when it is a plain ID, and never when it is an email address. never_send_real_ids
#     rules it out.
#   - It has no dependencies. It uses only what comes with Python.

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ._filters import (
    MAX_LOOKED_AT,
    header_text,
    is_new_user,
    like_answer,
    looks_like_date,
    model_name,
    number_text,
    plain_id,
    private_name,
    public_address,
    safe_reason,
    safe_value,
    says_when_created,
    trim,
    utf16_length,
)

# Which Hatchling this is, and its version. It is sent with every request to the ingest service,
# in the header "X-MTD-SDK", so that Mind the Dragons can see which servers run an old version.
# It says nothing about the customer's server. Raise the version with every change to the code.
SDK = "hatchling-python"
SDK_VERSION = "0.4.0"

OUTCOMES = ("success", "pending", "input_required", "invalid_arguments", "error", "timeout", "cancelled", "unknown")
FAILURE_KINDS = ("validation", "permission", "timeout", "rate_limited", "upstream_4xx", "upstream_5xx", "cancelled", "internal")
# Why an input was not valid. A fixed list. Anything else is sent as "other".
INVALID_REASONS = ("missing", "wrong_type", "not_allowed_value", "wrong_format", "out_of_range", "other")
# The fields of a call's "_meta" in which AI apps send the ID of the chat a call belongs to.
CHAT_SOURCES = ("openai/session", "com.anthropic/session", "vscode.conversationId", "gen_ai.conversation.id", "sessionId")
# The name a chat's ID is scrambled under. It is not a name an ID of the customer's can have.
_CHAT_NAME = "(chat)"

_FORMAT_VERSION = 1
_MAX_QUEUE = 1000
_MAX_BATCH = 200
_PAUSE_ASK_EVERY_MS = 60 * 60 * 1000
_MAX_PAUSE_MS = 32 * 24 * 60 * 60 * 1000
_MAX_INVALID_INPUTS = 20
_MAX_VALUES = 20
# What the ingest service said is turned on is trusted for this long.
_SETTINGS_FRESH_MS = 60_000
_REMEMBERED_MS = 30 * 24 * 60 * 60 * 1000
_MAX_REPORTS = 100
_ASK_BEFORE_SENDING_MS = 3000
_ASK_EVERY_MS = 30_000
_MAX_REQUEST_CHARACTERS = 200_000
_MAX_ANSWER_BYTES = 64 * 1024
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.$-]{1,64}\Z")
_SAFE_TOOL = re.compile(r"^[A-Za-z0-9_.-]{1,128}\Z")
_ID_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}\Z")
MAX_OWN_IDS = 3
_MAX_ID_LENGTH = 512
_MAX_NAMES = 50
_NAMES_AGAIN_MS = 24 * 60 * 60 * 1000
_MAX_REMEMBERED_IDS = 5000
# The largest size and number of items sent. Anything larger is sent as this.
_MAX_ANSWER_FACT = 1_000_000_000
_SPACE_LIKE = re.compile("[\u0000-\u0020\u007f-\u00a0\u1680\u2000-\u200b\u2028\u2029\u202f\u205f\u3000\ufeff]+")

Send = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, Optional[bytes]]]

# Where records go when the customer's code gives no address. It is the same for every server.
DEFAULT_ENDPOINT = "https://ingest.mindthedragons.com"
_MAX_ENDPOINT = 500
# Each part can be read in one way only, so a long text takes no time. ASCII: without it, a few other letters count as "k" and "s".
_ENDPOINT = re.compile(r"\A(?:(https?)://)?([a-z0-9-]+(?:\.[a-z0-9-]+)*|\[::1\])(:[0-9]{1,5})?(/[a-z0-9._~%/-]*)?\Z", re.IGNORECASE | re.ASCII)
# True once the log was told about an address that cannot be used, so it is said only once.
_told_about_endpoint = False
_telling = threading.Lock()


def clean_endpoint(given: Any) -> Optional[str]:
    """The address to send to, made safe: "https://" is added when it is missing, "http://" becomes
    "https://", and nothing given means the usual address. The key goes out with every request, so
    it never travels unprotected. Only a stand-in on this same computer may be reached over "http://".

    An address that cannot be used gives None: then nothing is sent, and the log says so once."""
    if given is None:
        return DEFAULT_ENDPOINT
    text = given.strip() if isinstance(given, str) else None
    if text == "":
        return DEFAULT_ENDPOINT
    parts = _ENDPOINT.search(text) if text is not None and len(text) <= _MAX_ENDPOINT else None
    host = parts.group(2) if parts else ""
    here = host.lower() in ("localhost", "127.0.0.1", "[::1]")
    if parts is None or (not here and "." not in host):
        _tell_about_endpoint()
        return None
    plain = (parts.group(1) or "").lower() == "http"
    port = parts.group(3) or ""
    # Port 80 is the port of "http://". It means nothing once the address is "https://".
    if plain and not here and port == ":80":
        port = ""
    return ("http" if plain and here else "https") + "://" + host + port + (parts.group(4) or "").rstrip("/")


def _tell_about_endpoint() -> None:
    """Says once in the log that the address cannot be used. It never repeats what was given: that
    could be the key, put in the wrong place. Python's own logging writes it to standard error
    unless the server's code says otherwise, never to standard output. Never raises."""
    global _told_about_endpoint
    try:
        with _telling:
            if _told_about_endpoint:
                return
            _told_about_endpoint = True
        logging.getLogger("mindthedragons").warning('Mind the Dragons: the "endpoint" setting is not a web address, so nothing is sent. Leave it out, or use %s', DEFAULT_ENDPOINT)
    except Exception:
        # A log that cannot be written to must never reach the customer's server.
        pass


# Requests that took too long and were left behind. They end by themselves.
_left_behind: List[threading.Thread] = []
_MAX_LEFT_BEHIND = 4


def _default_send(method: str, address: str, headers: Dict[str, str], body: Optional[bytes], timeout: float) -> Tuple[int, Optional[bytes]]:
    """Sends one request, and gives up after "timeout" seconds in all, however slowly the answer
    comes in. Python itself only limits each wait on the network, so the request gets a thread of
    its own. Returns the status and at most 64 KB of the answer."""
    _left_behind[:] = [one for one in _left_behind if one.is_alive()]
    if len(_left_behind) >= _MAX_LEFT_BEHIND:
        raise TimeoutError("earlier requests are still open")
    out: List[Any] = []

    def run() -> None:
        try:
            out.append(_send_once(method, address, headers, body, timeout))
        except Exception as error:
            out.append(error)

    sender = threading.Thread(target=run, name="mindthedragons-send", daemon=True)
    try:
        sender.start()
    except RuntimeError:
        # A program that is ending may not start a thread any more.
        return _send_once(method, address, headers, body, timeout)
    sender.join(timeout)
    if not out:
        _left_behind.append(sender)
        raise TimeoutError("the service took too long")
    if isinstance(out[0], Exception):
        raise out[0]
    return out[0]


def _send_once(method: str, address: str, headers: Dict[str, str], body: Optional[bytes], timeout: float) -> Tuple[int, Optional[bytes]]:
    """Sends one request with what comes with Python."""
    deadline = time.monotonic() + timeout
    request = urllib.request.Request(address, data=body, method=method)
    # Python follows a redirect. Headers added this way, and the key is in one, do not go along to another address.
    for name, value in headers.items():
        request.add_unredirected_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            read = bytearray()
            while len(read) <= _MAX_ANSWER_BYTES:
                if time.monotonic() > deadline:
                    raise TimeoutError("the service took too long")
                piece = response.read1(16 * 1024)
                if not piece:
                    break
                read += piece
            return response.status, (bytes(read) if len(read) <= _MAX_ANSWER_BYTES else None)
    except urllib.error.HTTPError as refused:
        try:
            refused.close()
        except Exception:
            pass
        return refused.code, None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _fact(value: Any) -> Optional[int]:
    """A size or a count as it is sent: a whole number from 0 up, and never more than a billion."""
    if not _is_number(value) or isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
        return None
    return min(int(value), _MAX_ANSWER_FACT) if value >= 0 else None


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def stable_json(value: Any) -> str:
    """Writes a value as JSON with the keys of every object in alphabetical order, so the same definition always gives the same text."""
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(stable_json(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(str(key), ensure_ascii=False) + ":" + stable_json(value[key]) for key in sorted(value, key=str)) + "}"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return "null"
    if isinstance(value, (bool, int, float)):
        text = number_text(value)
        return text if text not in ("NaN", "Infinity", "-Infinity") else "null"
    return "null"


def tool_version(definition: Any) -> str:
    """A fingerprint of one tool definition: the first 16 hex characters of its SHA-256."""
    return hashlib.sha256(stable_json(definition).encode("utf8")).hexdigest()[:16]


def _clean_chat(chat: Any, source: Any) -> Optional[Tuple[str, str]]:
    """Reads the ID of a call's chat: text of 512 characters at most, from one of the known fields."""
    if not isinstance(chat, str) or utf16_length(chat) > 2 * _MAX_ID_LENGTH:
        return None
    if not isinstance(source, str) or source not in CHAT_SOURCES:
        return None
    text = trim(chat)
    return (text, source) if text != "" and utf16_length(text) <= _MAX_ID_LENGTH else None


def _clean_identity(given: Any) -> Optional[List[Tuple[str, str]]]:
    """Reads who a call is for from what the customer's code gave: "user" and "account" first,
    then up to three IDs of the customer's own naming. An ID is text or a number. A name that says
    it holds something private, such as "email" or "token", is left out, and so is an empty or very
    long ID, the date an account was created, and any text that is written as a date."""
    if not isinstance(given, dict):
        return None
    out: List[Tuple[str, str]] = []

    def take(name: Any) -> bool:
        raw = given[name]
        if not isinstance(name, str):
            return False
        if isinstance(raw, str):
            if utf16_length(raw) > 2 * _MAX_ID_LENGTH:
                return False
        elif not _is_number(raw) or not math.isfinite(raw):
            return False
        if not _ID_NAME.search(name) or private_name(name) or says_when_created(name):
            return False
        text = trim(raw if isinstance(raw, str) else number_text(raw))
        if text == "" or utf16_length(text) > _MAX_ID_LENGTH:
            return False
        # A date is not an ID. This catches a creation date given under a name of the customer's own.
        if isinstance(raw, str) and looks_like_date(text):
            return False
        out.append((name, text))
        return True

    for name in ("user", "account"):
        if name in given:
            take(name)
    own = 0
    for name in given:
        if own >= MAX_OWN_IDS:
            break
        if name not in ("user", "account") and take(name):
            own += 1
    return out or None


def _safe_identity(given: Any) -> Optional[List[Tuple[str, str]]]:
    try:
        return _clean_identity(given)
    except Exception:
        return None


class _KnownTool:
    __slots__ = ("definition", "inputs", "required", "version")

    def __init__(self, definition: Dict[str, Any]) -> None:
        schema = definition.get("inputSchema")
        schema = schema if isinstance(schema, dict) else {}
        properties = schema.get("properties")
        required = schema.get("required")
        self.definition = definition
        self.inputs: List[str] = [name for name in properties if isinstance(name, str)] if isinstance(properties, dict) else []
        self.required: List[str] = [name for name in required if isinstance(name, str)] if isinstance(required, list) else []
        self.version: Optional[str] = None


class _Queued:
    """One call that waits in memory for the next batch."""

    __slots__ = (
        "id", "time", "tool", "outcome", "failure_kind", "duration_ms", "answer", "input_bytes", "client", "user_agent", "vendor_client",
        "known", "invalid", "not_in_definition", "given", "sent", "version", "identity", "new_user", "intent", "intent_text", "model",
        "model_name", "liked", "error_text", "chat", "chat_value", "ids",
    )


class _Reported:
    """A report from an agent that waits for the next batch, with who sent it."""

    __slots__ = ("id", "time", "kind", "text", "client", "user_agent", "vendor_client", "identity", "new_user", "model", "model_name", "chat", "chat_value", "ids")


class Recorder:
    """Keeps the facts of tool calls in memory and sends them to Mind the Dragons.

    Make one with create_recorder(). record() never raises and never waits on the network.
    """

    def __init__(
        self,
        key: str,
        endpoint: Optional[str] = None,
        *,
        tools: Optional[Sequence[Dict[str, Any]]] = None,
        timeout: float = 10.0,
        never_send_values: Any = False,
        id_secret: Optional[str] = None,
        never_send_real_ids: Any = False,
        never_send_address: Any = False,
        send: Optional[Send] = None,
        now: Optional[Callable[[], float]] = None,
        wall: Optional[Callable[[], float]] = None,
    ) -> None:
        self._key = key if isinstance(key, str) else ""
        cleaned = clean_endpoint(endpoint)
        # Without a key or a usable address nothing leaves this server.
        self._usable = bool(self._key) and cleaned is not None
        base = cleaned or ""
        self.endpoint = base
        self._address = base + "/v1/records"
        self._settings_address = base + "/v1/settings"
        self._timeout = timeout if _is_number(timeout) and timeout > 0 else 10.0
        self._send: Send = send or _default_send
        # A clock that only goes forward, in milliseconds, and the clock on the wall, in milliseconds since 1970.
        self._now = now or (lambda: time.monotonic() * 1000)
        self._wall = wall or (lambda: time.time() * 1000)
        # Anything but a plain "no" rules values out, so a setting read from the environment as the text "true" or "1" works as meant.
        self._no_values = bool(never_send_values)
        self._no_real_ids = bool(never_send_real_ids)
        self._no_address = bool(never_send_address)
        # IDs are scrambled with a secret that is on this server: the customer's own, or the server's key.
        self._id_secret = (id_secret if isinstance(id_secret, str) and id_secret != "" else self._key).encode("utf8")
        self._scrambled: Dict[str, str] = {}
        # The real IDs that were sent, and when, so the same one is not sent with every call.
        self._names_sent: Dict[str, float] = {}
        self._real_ids: set = set()
        # What the customer turned on in the app: for each tool, for each input, when its value is sent.
        self._turned_on: Dict[str, Dict[str, str]] = {}
        self._turned_on_at = -math.inf
        self._intent_on = False
        self._missing_on = False
        self._feedback_on = False
        self._model_on = False
        self._like_on = False
        self._errors_on = False
        self._known = False
        self._known_at = -math.inf
        self._asked_at = -math.inf
        self._ask_failed_at = -math.inf
        self._tools: Dict[str, _KnownTool] = {}
        self._queue: List[_Queued] = []
        self._reports: List[_Reported] = []
        self._dropped = 0
        # The address this server was last reached at, in its safe form. It goes out with each batch.
        self._reached_at: Optional[str] = None
        # The service can say that the server's plan takes no more records until a moment. Until then nothing is sent.
        self._paused_until = 0.0
        self._pause_asked_at = -math.inf
        # Where the switches are remembered between one start and the next, and what was last written there.
        self._memory_file: Optional[str] = None
        self._remembered_text = ""
        self._remembered_at = -math.inf
        # One lock for what is kept in memory, and one so that only one batch is on its way at a time.
        self._lock = threading.RLock()
        self._sending = threading.Lock()
        self.set_tools(tools or [])

    # ---- What the server's code calls ----

    def set_tools(self, tools: Sequence[Dict[str, Any]]) -> None:
        """Call again whenever the server's tool definitions change."""
        try:
            known: Dict[str, _KnownTool] = {}
            for definition in tools:
                if isinstance(definition, dict) and isinstance(definition.get("name"), str):
                    known[definition["name"]] = _KnownTool(definition)
            with self._lock:
                self._tools = known
        except Exception:
            # A problem in our code must never reach the customer's server.
            pass

    def record(self, call: Optional[Dict[str, Any]] = None, **facts: Any) -> None:
        """Adds one call to the list in memory. Fast, and never raises.

        The facts: tool, outcome, and optionally failure_kind, invalid_inputs, inputs, identity,
        duration_ms, answer, input_bytes, client, user_agent, vendor_client, server_address, time.
        """
        try:
            with self._lock:
                self._record({**(call or {}), **facts})
        except Exception:
            with self._lock:
                self._dropped += 1

    def dropped(self) -> int:
        """How many records were given up on since the start."""
        return self._dropped

    def lost(self) -> None:
        """Notes one call that was given up on before it got here. Never raises."""
        with self._lock:
            self._dropped += 1

    def restrict(self, never_send_values: Any = False, never_send_real_ids: Any = False, never_send_address: Any = False) -> None:
        """For a second server that is given to the one line with the same key: what either one
        says is never sent is never sent for both, from now on. Nothing is ever allowed again here."""
        with self._lock:
            self._no_values = self._no_values or bool(never_send_values)
            self._no_real_ids = self._no_real_ids or bool(never_send_real_ids)
            self._no_address = self._no_address or bool(never_send_address)
            if self._no_address:
                self._reached_at = None

    def paused(self) -> bool:
        """Whether the service has paused this server: its plan takes no more records for now."""
        return self._wall() < self._paused_until

    def waiting(self) -> bool:
        """Whether anything waits in memory to be sent."""
        return bool(self._queue or self._reports)

    # ---- Keeping a call ----

    def _settings_are_fresh(self) -> bool:
        return self._now() - self._turned_on_at <= _SETTINGS_FRESH_MS

    def _knows(self) -> bool:
        """Whether this copy knows which settings are on, and came to know it in the last 30 days."""
        return self._known and abs(self._wall() - self._known_at) <= _REMEMBERED_MS

    def _record(self, call: Dict[str, Any]) -> None:
        if call.get("server_address") and not self._no_address:
            self._reached_at = public_address(call.get("server_address")) or self._reached_at
        if len(self._queue) >= _MAX_QUEUE:
            self._dropped += 1
            return
        # A tool's name is sent as it is. Text that is not a plain name could be something an agent
        # wrote, so such a call is not recorded at all.
        tool = call.get("tool")
        if not isinstance(tool, str) or not _SAFE_TOOL.search(tool):
            return
        outcome = call.get("outcome")
        if outcome not in OUTCOMES:
            return
        known = self._tools.get(tool)
        invalid: List[Dict[str, str]] = []
        not_in_definition = 0
        for item in call.get("invalid_inputs") or []:
            name = item.get("name") if isinstance(item, dict) else None
            # Only a name that the tool's own definition contains is kept. Anything else could be text an agent wrote.
            allowed = known is not None and isinstance(name, str) and name in known.inputs and _SAFE_NAME.search(name) is not None
            if not allowed or len(invalid) >= _MAX_INVALID_INPUTS:
                not_in_definition += 1
                continue
            reason = item.get("reason")
            invalid.append({"name": name, "reason": reason if reason in INVALID_REASONS else "other"})

        item = _Queued()
        moment = call.get("time")
        item.time = moment if isinstance(moment, datetime) else datetime.fromtimestamp(self._wall() / 1000, timezone.utc)
        item.id = str(uuid.uuid4())
        item.tool = tool
        item.outcome = outcome
        item.failure_kind = call.get("failure_kind") if call.get("failure_kind") in FAILURE_KINDS else None
        item.duration_ms = call.get("duration_ms")
        item.answer = call.get("answer") if isinstance(call.get("answer"), dict) else None
        item.input_bytes = call.get("input_bytes")
        item.client = call.get("client")
        item.user_agent = call.get("user_agent")
        item.vendor_client = call.get("vendor_client")
        item.known = known
        item.invalid = invalid
        item.not_in_definition = not_in_definition
        # The call's inputs are not kept with the facts. Only the small copy made by _keep_inputs is.
        item.given = self._keep_inputs(tool, call.get("inputs"), known)
        item.sent = set()
        item.version = None
        item.identity = _safe_identity(call.get("identity"))
        item.new_user = is_new_user(call.get("identity"), _moment_ms(item.time))
        item.ids = None
        chat = _clean_chat(call.get("chat"), call.get("chat_source"))
        item.chat = chat
        item.chat_value = None

        # The message of a call that did not work is kept only after the filter for secrets, and not
        # at all once this copy knows that "error messages" is off, which it is unless the customer turned it on.
        item.error_text = None
        error_text = call.get("error_text")
        if not self._no_values and isinstance(error_text, str) and trim(error_text) != "" and (self._errors_on or not self._knows()):
            item.error_text = safe_reason(error_text)

        # What the switches in the app add. Each is kept only when the customer's code allows them.
        item.intent = item.intent_text = item.model = item.model_name = item.liked = None
        if call.get("intent_on") is True and not self._no_values:
            item.intent = "none"
            intent_text = call.get("intent_text")
            if isinstance(intent_text, str) and trim(intent_text) != "":
                item.intent_text = safe_reason(intent_text)
                item.intent = "removed" if item.intent_text is None else "given"
            item.model = "none"
            model_text = call.get("model_text")
            if isinstance(model_text, str) and _SPACE_LIKE.sub(" ", model_text[: 2 * MAX_LOOKED_AT]).strip(" ") != "":
                item.model_name = model_name(model_text)
                item.model = "removed" if item.model_name is None else "given"
            item.liked = like_answer(call.get("like_text")) or "none"
        self._queue.append(item)

    def _keep_inputs(self, tool: str, given: Any, known: Optional[_KnownTool]) -> Optional[Dict[str, Any]]:
        """Keeps a small copy of what the agent sent, in memory, until the batch has gone out.

        Only inputs that the tool's own definition contains are kept, only text, numbers and true
        or false, a few of them, and a long text is cut. Nothing is kept when the customer's code
        rules values out, when the tool's definition is not known, or when the service said moments
        ago that nothing is on for this tool.
        """
        if self._no_values or known is None or not isinstance(given, dict):
            return None
        if self._settings_are_fresh() and tool not in self._turned_on:
            return None
        kept: Dict[str, Any] = {}
        for name, value in given.items():
            if len(kept) >= _MAX_VALUES:
                break
            if not isinstance(name, str) or name not in known.inputs or not _SAFE_NAME.search(name):
                continue
            if isinstance(value, str):
                kept[name] = value[: 2 * MAX_LOOKED_AT]
            elif isinstance(value, (bool, int, float)):
                kept[name] = value
        return kept or None

    def report(self, text: Any, kind: str = "missing", seen: Optional[Dict[str, Any]] = None) -> None:
        """Notes what an agent reported through an added tool. Fast, and never raises."""
        try:
            with self._lock:
                if self._no_values or len(self._reports) >= _MAX_REPORTS or kind not in ("missing", "problem", "praise"):
                    return
                safe = safe_reason(text)
                if safe is None:
                    return
                seen = seen or {}
                one = _Reported()
                moment = seen.get("time")
                one.time = moment if isinstance(moment, datetime) else datetime.fromtimestamp(self._wall() / 1000, timezone.utc)
                one.id = str(uuid.uuid4())
                one.kind = kind
                one.text = safe
                one.client = header_text(seen.get("client")).strip(" ")[:100]
                one.user_agent = header_text(seen.get("user_agent"))
                one.vendor_client = header_text(seen.get("vendor_client"))
                one.identity = _safe_identity(seen.get("identity"))
                one.new_user = is_new_user(seen.get("identity"), _moment_ms(one.time))
                one.ids = None
                one.chat = _clean_chat(seen.get("chat"), seen.get("chat_source"))
                one.chat_value = None
                one.model = one.model_name = None
                if seen.get("intent_on") is True:
                    one.model = "none"
                    model_text = seen.get("model_text")
                    if isinstance(model_text, str) and _SPACE_LIKE.sub(" ", model_text[: 2 * MAX_LOOKED_AT]).strip(" ") != "":
                        one.model_name = model_name(model_text)
                        one.model = "removed" if one.model_name is None else "given"
                self._reports.append(one)
        except Exception:
            pass

    # ---- What the switches in the app say ----

    def intent_listed(self) -> bool:
        return self._intent_on and not self._no_values and self._knows()

    def model_listed(self) -> bool:
        return self._model_on and not self._no_values and self._knows()

    def like_listed(self) -> bool:
        return self._like_on and not self._no_values and self._knows()

    def missing_listed(self) -> bool:
        return self._missing_on and not self._no_values and self._knows()

    def missing_known_off(self) -> bool:
        return not self._missing_on and self._knows()

    def feedback_listed(self) -> bool:
        return self._feedback_on and not self._no_values and self._knows()

    def feedback_known_off(self) -> bool:
        return not self._feedback_on and self._knows()

    def _take_settings(self, answer: Any) -> None:
        """Reads what is turned on from an answer of the ingest service. An answer without that part changes nothing."""
        settings = answer.get("settings") if isinstance(answer, dict) else None
        if not isinstance(settings, dict):
            return
        listed = settings.get("values")
        real = settings.get("real_ids")
        if not isinstance(listed, dict) and not isinstance(real, list):
            return
        with self._lock:
            # The answer says what is on. Whatever it does not list is off: values and real IDs alike.
            self._real_ids = {name for name in real if isinstance(name, str) and _ID_NAME.search(name)} if isinstance(real, list) else set()
            turned_on: Dict[str, Dict[str, str]] = {}
            for tool, inputs in (listed if isinstance(listed, dict) else {}).items():
                turned_on[tool] = {name: mode for name, mode in (inputs.items() if isinstance(inputs, dict) else ()) if mode in ("all", "rejected")}
            self._turned_on = turned_on
            self._intent_on = settings.get("intent") is True
            self._missing_on = settings.get("missing") is True
            self._feedback_on = settings.get("feedback") is True
            self._model_on = settings.get("model") is True
            self._like_on = settings.get("like") is True
            # A word and not a yes or no: only the word this code knows turns it on.
            self._errors_on = settings.get("errors") == "message"
            # A moment the service names, never one further away than a little over a month: an
            # answer that is wrong cannot silence a server for good.
            pause = _parse_moment(settings.get("pause_until"))
            was_paused = self._wall() < self._paused_until
            self._paused_until = min(pause, self._wall() + _MAX_PAUSE_MS) if pause is not None else 0.0
            if self._wall() < self._paused_until and not was_paused:
                self._pause_asked_at = self._now()
            self._turned_on_at = self._now()
            self._known = True
            self._known_at = self._wall()

    def _forget(self) -> None:
        """The service says the server's key is not valid. Nothing a switch adds is listed any more."""
        with self._lock:
            self._errors_on = self._intent_on = self._model_on = self._like_on = self._missing_on = self._feedback_on = False
            self._known = True
            self._known_at = self._wall()

    # ---- What a server remembers about the switches between one start and the next ----
    #
    # A server that has just started does not know which switches are on in the Mind the Dragons
    # app until the ingest service has answered once. A server that is started for each chat, as
    # one over standard input and output is, would then never list what a switch adds. So a server
    # that allows the switches keeps which of them are on in a small file in the cache folder of
    # the computer it runs on, and a server that starts reads it at once. The file holds six
    # yes-or-no values and a time, and nothing else. What it says counts for 30 days at most, and
    # what the service says replaces it.

    def use_memory(self, folder: Optional[str], endpoint: str) -> None:
        """Says where the switches are remembered, and reads what an earlier start knew. It is
        called once, when the server is given to the one line, never during a call. Never raises."""
        try:
            if not folder or self._no_values:
                return
            # The name holds a fingerprint of the server's key, so that it cannot be guessed and holds nothing of the key.
            name = hashlib.sha256(("mindthedragons-settings-v1\n" + endpoint + "\n" + self._key).encode("utf8")).hexdigest()[:32]
            with self._lock:
                self._memory_file = os.path.join(folder, "switches-" + name + ".json")
                if self._known:
                    return
                with open(self._memory_file, "rb") as file:
                    text = file.read(1001)
                if len(text) > 1000:
                    return
                said = json.loads(text)
                at = said.get("at") if isinstance(said, dict) else None
                if not _is_number(at) or at <= 0:
                    return
                # What is remembered is not used when it is too old or says it is from the future.
                age = self._wall() - at
                if not (-5 * 60 * 1000 <= age <= _REMEMBERED_MS):
                    return
                self._intent_on = said.get("intent") is True
                self._model_on = said.get("model") is True
                self._like_on = said.get("like") is True
                self._missing_on = said.get("missing") is True
                self._feedback_on = said.get("feedback") is True
                self._errors_on = said.get("errors") is True
                self._known = True
                self._known_at = at
        except Exception:
            # Nothing is remembered. The server then lists nothing until it has heard from the service.
            pass

    def _remember(self) -> None:
        """Writes which switches are on to the file, after the service said so. It writes when
        something changed, and otherwise once an hour. Never raises."""
        try:
            file = self._memory_file
            if not file or self._no_values:
                return
            said = {"intent": self._intent_on, "model": self._model_on, "like": self._like_on, "missing": self._missing_on, "feedback": self._feedback_on, "errors": self._errors_on}
            text = json.dumps(said)
            if text == self._remembered_text and self._now() - self._remembered_at < 60 * 60 * 1000:
                return
            os.makedirs(os.path.dirname(file), mode=0o700, exist_ok=True)
            # Written under another name first, so that a server that starts never reads half a file.
            draft = file + ".tmp"
            with open(draft, "w", encoding="utf8") as out:
                json.dump({**said, "at": int(self._wall())}, out)
            os.replace(draft, file)
            # Noted only once it is written, so that a write that failed is tried again.
            self._remembered_text, self._remembered_at = text, self._now()
        except Exception:
            pass

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": "Bearer " + self._key, "X-MTD-SDK": SDK + "/" + SDK_VERSION, "User-Agent": SDK + "/" + SDK_VERSION}

    def _ask(self, within_ms: float) -> None:
        """Asks the service once what is turned on. Never raises, and notes when it got no usable answer."""
        before = self._turned_on_at
        try:
            status, body = self._send("GET", self._settings_address, self._headers(), None, max(0.1, within_ms / 1000))
            if 200 <= status < 300:
                settings = _read_json(body)
                if settings is not None:
                    self._take_settings({"settings": settings})
                    self._remember()
            elif status in (401, 403):
                # The key is not valid any more, for example because the server was removed in the app.
                self._forget()
                self._remember()
        except Exception:
            # Nothing is known. What was known before stays until it is too old to trust.
            pass
        finally:
            if self._turned_on_at == before:
                self._ask_failed_at = self._now()

    def refresh_is_due(self) -> bool:
        """Whether refresh() would ask now. It only looks at what is in memory."""
        return self._usable and self._now() - self._turned_on_at >= _ASK_EVERY_MS and self._now() - self._asked_at >= _ASK_EVERY_MS

    def refresh(self) -> None:
        """Asks the ingest service what is turned on, unless it said so or was asked a short while ago. Never raises."""
        try:
            if not self._usable or self._now() - self._turned_on_at < _ASK_EVERY_MS or self._now() - self._asked_at < _ASK_EVERY_MS:
                return
            self._asked_at = self._now()
            self._ask(self._timeout * 1000)
        except Exception:
            pass

    # ---- Sending ----

    def _scramble(self, name: str, value: str) -> str:
        """Scrambles one ID: a keyed fingerprint (HMAC-SHA-256) of the ID and its name, cut to 32 hex
        characters. The same ID always gives the same text, and the text cannot be turned back into
        the ID without the secret."""
        what = name + "\x00" + value
        known = self._scrambled.get(what)
        if known is not None:
            return known
        text = hmac.new(self._id_secret, ("mindthedragons-id-v1\x00" + what).encode("utf8"), hashlib.sha256).hexdigest()[:32]
        if len(self._scrambled) >= _MAX_REMEMBERED_IDS:
            self._scrambled.clear()
        self._scrambled[what] = text
        return text

    def _scramble_ids(self, item: Any) -> None:
        """Scrambles the IDs of one call. If that fails, the call goes out without them. An ID is never sent in its place."""
        if item.identity:
            try:
                item.ids = [{"name": name, "value": self._scramble(name, value)} for name, value in item.identity]
            except Exception:
                item.identity = None
                item.ids = None
        if item.chat:
            try:
                item.chat_value = self._scramble(_CHAT_NAME, item.chat[0])
            except Exception:
                item.chat = None

    def _values_of(self, item: _Queued) -> List[Dict[str, Any]]:
        """The values of one call that may be sent now and have not been sent yet: an input the
        customer turned on for every call, or one turned on for rejected calls when this call was
        rejected because of it. Nothing is sent on what the service said a while ago. Each value
        goes through the filter for secrets."""
        out: List[Dict[str, Any]] = []
        if self._no_values or not item.given or not self._settings_are_fresh():
            return out
        modes = self._turned_on.get(item.tool)
        if not modes:
            return out
        for name, raw in item.given.items():
            if name in item.sent:
                continue
            mode = modes.get(name)
            reason = next((one["reason"] for one in item.invalid if one["name"] == name), None)
            # "other" means the input was only mentioned in the server's message. That is enough to
            # count the call against the input, and not enough to send its value as the rejected one.
            rejected = reason is not None and reason != "other"
            if mode != "all" and not (mode == "rejected" and rejected):
                continue
            item.sent.add(name)
            value = safe_value(name, raw)
            if value is not None:
                out.append({"name": name, "value": value, **({"rejected": True} if rejected else {})})
        return out

    def _definition_of(self, item: _Queued) -> Optional[Tuple[str, Dict[str, Any]]]:
        if item.known is None or not item.version:
            return None
        return item.version, {
            "v": _FORMAT_VERSION,
            "type": "tool_definition",
            "id": "def-" + item.version,
            "time": _iso(item.time),
            "tool": item.tool,
            "tool_version": item.version,
            "inputs": [name for name in item.known.inputs if _SAFE_NAME.search(name)],
            "required": [name for name in item.known.required if _SAFE_NAME.search(name)],
        }

    def _values_record(self, item: _Queued, prefix: str, values: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]]]:
        record = {
            "v": _FORMAT_VERSION,
            "type": "tool_values",
            "id": prefix + "-" + item.id,
            "time": _iso(item.time),
            "tool": item.tool,
            **({"tool_version": item.version} if item.version else {}),
            "call_id": item.id,
            "values": values,
        }
        return record, self._definition_of(item)

    def _names_of(self, batch: List[_Queued]) -> List[Dict[str, str]]:
        """The real IDs of a batch that may be sent now: for an ID the customer turned on in the app,
        when the service said so moments ago, when it is a plain ID, and when it was not sent in the
        last day. Each goes next to its scrambled form."""
        out: List[Dict[str, str]] = []
        if self._no_real_ids or not self._real_ids or not self._settings_are_fresh():
            return out
        taken = set()
        for item in batch:
            for at, (name, real) in enumerate(item.identity or []):
                value = item.ids[at]["value"] if item.ids and at < len(item.ids) else None
                if value is None or name not in self._real_ids or not plain_id(real):
                    continue
                what = name + "\x00" + value
                sent_at = self._names_sent.get(what)
                if what in taken or (sent_at is not None and self._now() - sent_at < _NAMES_AGAIN_MS):
                    continue
                taken.add(what)
                out.append({"name": name, "value": value, "real": real})
        return out

    def _names_records(self, names: List[Dict[str, str]]) -> List[Tuple[Dict[str, Any], None]]:
        out = []
        for at in range(0, len(names), _MAX_NAMES):
            out.append(({"v": _FORMAT_VERSION, "type": "identity_names", "id": "idn-" + str(uuid.uuid4()), "time": _iso(datetime.fromtimestamp(self._wall() / 1000, timezone.utc)), "names": names[at: at + _MAX_NAMES]}, None))
        return out

    def _remember_names(self, names: List[Dict[str, str]]) -> None:
        """Notes which real IDs were sent. A real ID whose name the service no longer lists was not kept, so it is not noted."""
        if len(self._names_sent) + len(names) > _MAX_REMEMBERED_IDS:
            self._names_sent.clear()
        for one in names:
            if one["name"] in self._real_ids and self._settings_are_fresh():
                self._names_sent[one["name"] + "\x00" + one["value"]] = self._now()

    def _post_once(self, records: List[Dict[str, Any]]) -> bool:
        """Sends one request. Two tries: the second covers a service that was still starting."""
        body = _json({"records": records}).encode("utf8")
        headers = {**self._headers(), "Content-Type": "application/json", **({"X-MTD-Address": self._reached_at} if self._reached_at else {})}
        for _attempt in range(2):
            try:
                status, answer = self._send("POST", self._address, headers, body, self._timeout)
                if 200 <= status < 300:
                    said = _read_json(answer)
                    if said is not None:
                        self._take_settings(said)
                        self._remember()
                    return True
                # A refusal such as a wrong key will not change on a second try.
                if status < 500 and status != 429:
                    return False
            except Exception:
                # Try once more.
                pass
        return False

    def _post(self, outgoing: List[Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]]]]) -> bool:
        """Sends records in requests that stay under the ingest service's limits. Every request
        starts with the tool definitions its records need, because the service checks input names
        against them. Each record keeps its id, so a request that arrives twice is counted once."""
        records: List[Dict[str, Any]] = []
        definitions: set = set()
        size = 0
        for record, definition in outgoing:
            needed = definition if definition and definition[0] not in definitions else None
            added = len(_json(record)) + (len(_json(needed[1])) if needed else 0)
            if records and (len(records) >= _MAX_BATCH or size + added > _MAX_REQUEST_CHARACTERS):
                if not self._post_once(records):
                    return False
                records, definitions, size = [], set(), 0
                needed = definition
            if needed:
                definitions.add(needed[0])
                records.append(needed[1])
            records.append(record)
            size += added
        return not records or self._post_once(records)

    def flush(self) -> None:
        """Sends what is in the list. It waits on the network, so it runs on the Hatchling's own
        thread. A server's code only calls it where the platform stops all work once an answer is
        out, or before the program ends. Never raises."""
        try:
            with self._sending:
                self._flush()
        except Exception:
            pass

    def _flush(self) -> None:
        with self._lock:
            batch, self._queue = self._queue, []
            told, self._reports = self._reports, []
        if not batch and not told:
            return
        if not self._usable:
            return
        # Paused by the service: nothing is sent.
        if self._wall() < self._paused_until:
            if self._now() - self._pause_asked_at >= _PAUSE_ASK_EVERY_MS:
                self._pause_asked_at = self._now()
                self._ask(min(self._timeout * 1000, _ASK_BEFORE_SENDING_MS))
            if self._wall() < self._paused_until:
                return
        try:
            # What a switch in the app adds is sent only when the service said moments ago that the
            # customer has it turned on. This runs after the answer has gone out, so asking first
            # makes nothing wait. It is not asked again when a question got no usable answer a
            # short while ago.
            wanted = bool(told) or any(item.intent is not None or (self._errors_on and item.error_text is not None) for item in batch)
            if not self._settings_are_fresh() and self._now() - self._ask_failed_at >= _ASK_EVERY_MS and wanted:
                self._asked_at = self._now()
                self._ask(min(self._timeout * 1000, _ASK_BEFORE_SENDING_MS))
            fresh = self._settings_are_fresh() and not self._no_values
            with_intent = self._intent_on and fresh
            with_model = self._model_on and fresh
            with_like = self._like_on and fresh
            with_errors = self._errors_on and fresh
            outgoing: List[Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]]]] = []
            for item in batch:
                # The definition of each tool goes along with every request that has a record about it.
                if item.known is not None:
                    if item.known.version is None:
                        item.known.version = tool_version(item.known.definition)
                    item.version = item.known.version
                self._scramble_ids(item)
                record: Dict[str, Any] = {"v": _FORMAT_VERSION, "type": "tool_call", "id": item.id, "time": _iso(item.time), "tool": item.tool}
                if item.version:
                    record["tool_version"] = item.version
                record["outcome"] = item.outcome
                if item.failure_kind:
                    record["failure_kind"] = item.failure_kind
                if item.invalid:
                    record["invalid_inputs"] = item.invalid
                if item.not_in_definition > 0:
                    record["invalid_inputs_not_in_definition"] = item.not_in_definition
                if _is_number(item.duration_ms) and math.isfinite(item.duration_ms):
                    record["duration_ms"] = max(0, int(math.floor(item.duration_ms + 0.5)))
                # What a successful call sent back: only whether it was empty, how many items, and its size.
                answer = item.answer
                if item.outcome == "success" and answer and isinstance(answer.get("empty"), bool) and _fact(answer.get("bytes")) is not None:
                    record["answer_empty"] = answer["empty"]
                    record["answer_bytes"] = _fact(answer.get("bytes"))
                    if _fact(answer.get("items")) is not None:
                        record["answer_items"] = _fact(answer.get("items"))
                # The size of what the agent sent. Never what it sent.
                if _fact(item.input_bytes) is not None:
                    record["input_bytes"] = _fact(item.input_bytes)
                if header_text(item.client).strip(" "):
                    record["client"] = header_text(item.client).strip(" ")[:100]
                if header_text(item.user_agent):
                    record["user_agent"] = header_text(item.user_agent)
                if header_text(item.vendor_client):
                    record["vendor_client"] = header_text(item.vendor_client)
                if item.ids:
                    record["identity"] = item.ids
                # "New" is said about the user, so it goes out only with the user's scrambled ID.
                if isinstance(item.new_user, bool) and item.ids and any(one["name"] == "user" for one in item.ids):
                    record["new_user"] = item.new_user
                # Which chat the call belongs to, when the AI app says so: the scrambled ID and the field it came in.
                if item.chat and item.chat_value:
                    record["chat"] = item.chat_value
                    record["chat_source"] = item.chat[1]
                if with_intent and item.intent:
                    record["intent"] = item.intent
                    if item.intent == "given" and item.intent_text is not None:
                        record["intent_text"] = item.intent_text
                if with_model and item.model:
                    record["model"] = item.model
                    if item.model == "given" and item.model_name is not None:
                        record["model_name"] = item.model_name
                if with_like and item.liked:
                    record["liked"] = item.liked
                # With "error messages" on: the message a call that did not work answered with, after the filter for secrets.
                if with_errors and item.error_text is not None and item.outcome != "success":
                    record["error_text"] = item.error_text
                outgoing.append((record, self._definition_of(item)))
                values = self._values_of(item)
                if values:
                    outgoing.append(self._values_record(item, "val", values))
            # What agents reported through an added tool, when the service said moments ago that the
            # customer has the switch for that kind of report turned on. Otherwise it is thrown away here.
            if fresh:
                for one in told:
                    if (not self._missing_on) if one.kind == "missing" else (not self._feedback_on):
                        continue
                    self._scramble_ids(one)
                    report: Dict[str, Any] = {"v": _FORMAT_VERSION, "type": "agent_report", "id": one.id, "time": _iso(one.time), "kind": one.kind, "text": one.text}
                    if one.client:
                        report["client"] = one.client
                    if one.user_agent:
                        report["user_agent"] = one.user_agent
                    if one.vendor_client:
                        report["vendor_client"] = one.vendor_client
                    if one.ids:
                        report["identity"] = one.ids
                    if isinstance(one.new_user, bool) and one.ids and any(i["name"] == "user" for i in one.ids):
                        report["new_user"] = one.new_user
                    if one.chat and one.chat_value:
                        report["chat"] = one.chat_value
                        report["chat_source"] = one.chat[1]
                    if with_model and one.model:
                        report["model"] = one.model
                        if one.model == "given" and one.model_name is not None:
                            report["model_name"] = one.model_name
                    outgoing.append((report, None))
            # Real IDs the customer turned on, when the service said so moments ago.
            names = self._names_of(batch)
            outgoing.extend(self._names_records(names))
            if not self._post(outgoing):
                raise RuntimeError("not accepted")
            self._remember_names(names)
        except Exception:
            # We give up on this batch. We do not promise that every record arrives.
            with self._lock:
                self._dropped += len(batch)
            return
        # The answer may have said that the server is paused. Then nothing more is sent.
        if self._wall() < self._paused_until:
            return
        try:
            # The answer just said what is turned on. A value that was not sent with its call,
            # because this copy had not heard yet or had heard too long ago, is sent now. So a
            # server never has to ask first, and nothing is sent on a guess.
            late: List[Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]]]] = []
            for item in batch:
                values = self._values_of(item)
                if values:
                    late.append(self._values_record(item, "va2", values))
            names = self._names_of(batch)
            late.extend(self._names_records(names))
            if late and self._post(late):
                self._remember_names(names)
        except Exception:
            # The calls themselves were recorded. Values and real IDs that could not be sent are given up on.
            pass


def _moment_ms(moment: datetime) -> float:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp() * 1000


def _read_json(body: Optional[bytes]) -> Any:
    """Reads an answer of the ingest service as JSON. None when it is empty, too large or cannot be read."""
    if not body or len(body) > _MAX_ANSWER_BYTES:
        return None
    try:
        return json.loads(body.decode("utf8"))
    except Exception:
        return None


_MOMENT = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?(Z|[+-][0-9]{2}:[0-9]{2})\Z")


def _parse_moment(text: Any) -> Optional[float]:
    """Reads a moment the service names, such as "2027-01-01T00:00:00Z", in milliseconds since 1970."""
    if not isinstance(text, str) or len(text) > 40:
        return None
    parts = _MOMENT.search(text)
    if not parts:
        return None
    try:
        year, month, day, hour, minute, second = (int(parts.group(at)) for at in range(1, 7))
        moment = datetime(year, month, day, hour, minute, min(second, 59), tzinfo=timezone.utc).timestamp() * 1000
        moment += int(((parts.group(7) or "") + "000")[:3])
        zone = parts.group(8)
        if zone != "Z":
            moment -= (-1 if zone[0] == "-" else 1) * (int(zone[1:3]) * 60 + int(zone[4:6])) * 60_000
        return moment
    except Exception:
        return None


def memory_folder() -> Optional[str]:
    """The folder the switches are remembered in: the cache folder of the computer. None when it has none."""
    try:
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA")
        elif sys.platform == "darwin":
            base = os.path.join(os.path.expanduser("~"), "Library", "Caches")
        else:
            base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        return os.path.join(base, "mindthedragons") if base and os.path.isabs(base) else None
    except Exception:
        return None
