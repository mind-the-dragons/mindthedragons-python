# The Mind the Dragons Hatchling for Python: the one-line install.
#
#   track(server, key=os.environ.get("MINDTHEDRAGONS_KEY"))
#
# It listens to what the server is asked and what it answers. The server's own code does not change.
#
# Rules this file must keep:
#   - It adds no waiting to the server's answer. While a call is under way it only notes the time
#     and keeps hold of what it was given. Everything else happens afterwards, on a thread of the
#     Hatchling's own: reading the request and the answer, working out the facts, and sending them.
#   - It never changes the request, the answer, or an error the server raises. The one exception
#     is what the switches in the Mind the Dragons app add, which the customer's own code has to
#     allow first with allow_app_switches=True (see _switches.py). Without it, nothing in this
#     file touches a request or an answer.
#   - It reads inputs and outputs only in memory, on the customer's server, to work out facts:
#     which tool, whether the call was rejected, and which input was not valid. Only those facts
#     are sent. By default no value is sent. What a tool sends back is never sent.
#   - Who a call is for is optional. The customer's code says it, with the "identify" setting or
#     the identify() function. Each ID is scrambled on the customer's server before it is sent.
#   - A problem in this file must never reach the customer's server. Every step is guarded.

from __future__ import annotations

import atexit
import collections
import collections.abc
import contextvars
import dataclasses
import functools
import inspect
import os
import threading
import time
import weakref
import zlib
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ._filters import INTENT_INPUT, LIKE_INPUT, MODEL_INPUT
from ._observe import Tools, _model_said, _sent_by, has_answer, read_events, read_messages, record_call
from . import _recorder
from ._recorder import Recorder
from ._switches import INTRODUCTIONS, Asked, adjust_event, event_end, id_key, introduction_with_additions, list_with_additions, own_tools, prepare, report_in, reported, says_no_such_tool, take_added

# A request larger than this is not recorded. An answer is read up to this size.
_MAX_REQUEST_BYTES = 256 * 1024
_MAX_ANSWER_BYTES = 2 * 1024 * 1024
# With the switches allowed, a request up to this size is read before the server runs. A larger one is passed on as it arrived.
_MAX_SWITCH_REQUEST = 1024 * 1024
# The customer's "identify" may take this long. After that the call is recorded without IDs.
_IDENTIFY_SECONDS = 2.0
# At most this many pieces of work wait for the Hatchling's thread. Past that, new ones are dropped.
_MAX_WAITING_WORK = 2000
# What waits holds on to what was asked and answered. Together that may be this much.
_MAX_WAITING_BYTES = 32 * 1024 * 1024
# How many connections' AI app names are remembered, for servers reached over HTTP.
_MAX_REMEMBERED_APPS = 2000


# ---- The Hatchling's own thread ----


class _Worker:
    """Runs the Hatchling's work on one thread of its own, so that a server's calls never wait for it."""

    def __init__(self) -> None:
        self._work: "collections.deque[Tuple[Callable[[], None], int]]" = collections.deque()
        self._waiting_bytes = 0
        self._to_send: "collections.OrderedDict[int, Recorder]" = collections.OrderedDict()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._thread: Optional[threading.Thread] = None
        self._pid: Optional[int] = None
        self._at_exit = False

    def _start(self) -> None:
        # Called with the lock held. After a fork, the thread of the first process is not in the new one.
        if self._thread is not None and self._thread.is_alive() and self._pid == os.getpid():
            return
        if self._pid is not None and self._pid != os.getpid():
            self._work.clear()
            self._waiting_bytes = 0
            self._to_send.clear()
        self._pid = os.getpid()
        self._thread = threading.Thread(target=self._run, name="mindthedragons", daemon=True)
        self._thread.start()
        if not self._at_exit:
            self._at_exit = True
            atexit.register(self.drain, 2.0)

    def submit(self, work: Callable[[], None], size: int = 0) -> bool:
        """Hands over a piece of work, and how many bytes it holds on to. Fast, and never raises.
        Returns False when too much waits already: the work is then not done."""
        try:
            with self._lock:
                if self._pid != os.getpid():
                    # What waited before a fork is the work of the first process.
                    self._start()
                if len(self._work) >= _MAX_WAITING_WORK or (self._work and self._waiting_bytes + size > _MAX_WAITING_BYTES):
                    return False
                self._work.append((work, size))
                self._waiting_bytes += size
                self._idle.clear()
                self._start()
            self._wake.set()
            return True
        except Exception:
            return False

    def send_soon(self, recorder: Recorder) -> None:
        """Has the recorder's list sent once the work that waits is done. Fast, and never raises."""
        try:
            with self._lock:
                self._to_send[id(recorder)] = recorder
                self._idle.clear()
                self._start()
            self._wake.set()
        except Exception:
            pass

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            while True:
                with self._lock:
                    work, size = self._work.popleft() if self._work else (None, 0)
                    self._waiting_bytes -= size
                    recorder = None
                    if work is None and self._to_send:
                        _, recorder = self._to_send.popitem(last=False)
                    if work is None and recorder is None:
                        self._idle.set()
                        break
                try:
                    if work is not None:
                        work()
                    elif recorder is not None:
                        recorder.flush()
                except Exception:
                    # A problem in our code must never reach the customer's server.
                    pass

    def drain(self, timeout: float = 5.0) -> bool:
        """Waits until the work that waits is done and sent, for at most "timeout" seconds."""
        try:
            return self._idle.wait(timeout)
        except Exception:
            return False


_worker = _Worker()


def flush(timeout: float = 5.0) -> bool:
    """Waits until everything the Hatchling has noted is sent, for at most "timeout" seconds.

    A server does not need it. Use it where the platform stops all work once an answer is out, or
    at the end of a short program. Returns whether everything was sent in time. Never raises.
    """
    return _worker.drain(timeout)


# ---- Settings ----


class _Settings:
    __slots__ = ("path", "identify", "still_working", "never_send_values", "switches", "recorder", "known")

    def __init__(self, recorder: Recorder, tools: Optional[Sequence[Dict[str, Any]]], path: Optional[str], identify: Any, still_working: Any, never_send_values: bool, switches: bool = False) -> None:
        self.recorder = recorder
        self.known = Tools(recorder, own_tools(tools) if tools is not None else None)
        self.path = path
        self.identify = identify
        self.still_working = still_working
        self.never_send_values = never_send_values
        # Whether the customer's code allows the switches that change what agents see. Only a plain
        # True counts, and never together with never_send_values.
        self.switches = switches is True and not never_send_values
        if self.switches:
            # What an earlier start of this server knew about the switches is read at once.
            recorder.use_memory(_recorder.memory_folder(), recorder.endpoint)

    def hear(self) -> None:
        """Has the ingest service asked, on the Hatchling's thread, what is turned on in the app.
        The recorder asks only when it has not heard or asked for a while. Nothing waits for it."""
        try:
            if self.switches and self.recorder.refresh_is_due():
                _worker.submit(self.recorder.refresh)
        except Exception:
            pass

    def listed(self) -> Dict[str, bool]:
        recorder = self.recorder
        return {"intent": recorder.intent_listed(), "model": recorder.model_listed(), "like": recorder.like_listed(), "missing": recorder.missing_listed(), "feedback": recorder.feedback_listed()}

    def known_off(self, report: Dict[str, Any]) -> bool:
        """Whether this copy of the server knows that the switch a report belongs to is off."""
        return self.recorder.missing_known_off() if report["kind"] == "missing" else self.recorder.feedback_known_off()


_recorders: Dict[Tuple[str, str, Optional[str]], Recorder] = {}
_recorders_lock = threading.Lock()


def _recorder_for(key: str, endpoint: str, id_secret: Optional[str], never: Dict[str, Any], timeout: float) -> Recorder:
    """Two servers with the same key share a recorder, unless their ID secrets differ. What either one never sends is not sent for both."""
    secret = id_secret if isinstance(id_secret, str) and id_secret != "" else None
    with _recorders_lock:
        recorder = _recorders.get((endpoint, key, secret))
        if recorder is None:
            recorder = Recorder(key, endpoint, timeout=timeout, id_secret=secret, **never)
            _recorders[(endpoint, key, secret)] = recorder
        else:
            recorder.restrict(**never)
        return recorder


class Seen:
    """What the "identify" setting is given about one call. Which parts are there depends on how the server is built.

    headers: the headers of the HTTP request the call came in, with names in small letters. Empty for a call that did not come over HTTP.
    context: for a server of an MCP package, what that package passed along with the call.
    request: the HTTP request as the server's own framework holds it, when there is one.
    scope: for a web app that is wrapped, the ASGI scope of the request.
    """

    __slots__ = ("headers", "context", "request", "scope")

    def __init__(self, headers: Optional[Dict[str, str]] = None, context: Any = None, request: Any = None, scope: Any = None) -> None:
        self.headers = headers or {}
        self.context = context
        self.request = request
        self.scope = scope


# What a server's own code noted with identify() for the call that is under way.
_noted: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("mindthedragons_noted", default=None)


def identify(**identity: Any) -> None:
    """Says who the call under way is for, from inside a tool: identify(user=user.id, account=account.id).

    It only notes the IDs in memory. It adds no waiting and never raises. It adds to what the
    "identify" setting says, and wins where both name the same ID. Each ID is scrambled on this
    server before it is sent. It works on a server that was given to track(), not on a wrapped web app.
    """
    try:
        note = _noted.get()
        if note is not None:
            note.update(identity)
    except Exception:
        # A problem in our code must never reach the customer's server.
        pass


def _who_is(settings: _Settings, seen: Seen, context: Optional[contextvars.Context], note: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Works out who a call is for: what the "identify" setting says, then what the server's code
    noted with identify(). It runs after the answer has gone out, on the Hatchling's thread, with
    what the request's own code could see. A setting that raises, or takes too long, says nothing."""
    out: Optional[Dict[str, Any]] = None
    if callable(settings.identify):
        said: List[Any] = []

        def ask() -> None:
            try:
                answer = context.run(settings.identify, seen) if context is not None else settings.identify(seen)
                if inspect.isawaitable(answer):
                    import asyncio

                    answer = context.run(asyncio.run, _wait_for(answer)) if context is not None else asyncio.run(_wait_for(answer))
                said.append(answer)
            except Exception:
                # Nothing is known from the setting.
                pass

        asker = threading.Thread(target=ask, name="mindthedragons-identify", daemon=True)
        asker.start()
        asker.join(_IDENTIFY_SECONDS)
        if said and isinstance(said[0], dict):
            out = dict(said[0])
    if note:
        out = {**(out or {}), **note}
    return out


async def _wait_for(answer: Any) -> Any:
    return await answer


def _headers_of(request: Any) -> Dict[str, str]:
    """The two request headers that are ever read. They tell which AI app made the call."""
    out: Dict[str, str] = {}
    try:
        headers = getattr(request, "headers", None)
        if headers is None:
            return out
        for name in ("user-agent", "x-anthropic-client"):
            value = headers.get(name)
            if isinstance(value, str):
                out[name] = value
    except Exception:
        pass
    return out


def _address_of(request: Any) -> Optional[str]:
    try:
        url = getattr(request, "url", None)
        return str(url) if url is not None else None
    except Exception:
        return None


def _plain(value: Any) -> Any:
    """What an MCP package holds as its own objects, written the way MCP writes it on the wire."""
    if value is None or isinstance(value, (dict, list, str, int, float, bool)):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(by_alias=True, mode="json", exclude_none=True)
    if isinstance(value, collections.abc.Mapping):
        return dict(value)
    return None


def _error_of(raised: BaseException) -> Dict[str, Any]:
    """An error a server raised, the way MCP writes it on the wire: a number and a message."""
    data = getattr(raised, "error", None)
    code = getattr(data, "code", None)
    message = getattr(data, "message", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return {"code": code, "message": message if isinstance(message, str) else ""}
    # Inputs that are not shaped the way MCP asks. The package answers this with "invalid params".
    if type(raised).__name__ == "ValidationError":
        return {"code": -32602, "message": ""}
    return {"code": -32603, "message": ""}


def _size_of(value: Any) -> int:
    """About how much memory something holds on to. It looks at a few parts of each list and object, so it takes no time worth naming."""
    left = [200]

    def look(part: Any, depth: int) -> int:
        left[0] -= 1
        if isinstance(part, (str, bytes)):
            return 64 + len(part)
        if part is None or isinstance(part, (bool, int, float)) or depth > 8 or left[0] <= 0:
            return 64
        if isinstance(part, (list, tuple)):
            some = part[:8]
            return 64 + (sum(look(one, depth + 1) for one in some) * len(part) // len(some) if some else 0)
        held = part if isinstance(part, dict) else getattr(part, "__dict__", None)
        if not isinstance(held, dict):
            return 64
        total = 64
        for at, one in enumerate(held.values()):
            if at >= 16:
                return total * len(held) // 16
            total += look(one, depth + 1)
        return total

    try:
        return look(value, 0)
    except Exception:
        return 64


def _hand_over(settings: _Settings, method: str, params: Any, result: Any, work: Callable[[], None]) -> None:
    """Has a finished request looked at on the Hatchling's thread. A call there is no room for is counted as given up on."""
    if not _worker.submit(work, _size_of(params) + _size_of(result)) and method == "tools/call":
        settings.recorder.lost()


def _finish(
    settings: _Settings,
    method: str,
    params: Any,
    result: Any,
    raised: Optional[BaseException],
    started: float,
    finished: float,
    called_at: float,
    request: Any,
    client: Optional[str],
    seen: Seen,
    context: Optional[contextvars.Context],
    note: Optional[Dict[str, Any]],
    taken: Optional[Dict[str, Any]] = None,
    report: Optional[Dict[str, Any]] = None,
) -> None:
    """Runs on the Hatchling's thread, after the answer has been handed back."""
    wire_params = _plain(params)
    wire_params = wire_params if isinstance(wire_params, dict) else {}
    wire_result = _plain(result) if raised is None else None
    wire_result = wire_result if isinstance(wire_result, dict) else None
    if method == "tools/list":
        if wire_result is not None:
            # The server's tools are learned from its own list, without what the switches added to it.
            settings.known.learn(wire_params, _own_list(wire_result) if settings.switches else wire_result)
        return
    if taken and isinstance(wire_params.get("arguments"), dict):
        # What a switch added to the call is not one of the tool's inputs.
        ours = {"intent": INTENT_INPUT, "model": MODEL_INPUT, "like": LIKE_INPUT}
        wire_params = {**wire_params, "arguments": {name: value for name, value in wire_params["arguments"].items() if name not in [ours[what] for what in taken]}}
    if raised is None and wire_result is None:
        return
    headers = _headers_of(request)
    seen.headers = _all_headers(request)
    if report is not None:
        # The agent got the answer of an added tool. What it reported says who sent it, the way a call does.
        settings.recorder.report(
            report["text"],
            report["kind"],
            {
                **_sent_by(wire_params, client),
                "user_agent": headers.get("user-agent"),
                "vendor_client": headers.get("x-anthropic-client"),
                "identity": _who_is(settings, seen, context, note),
                "intent_on": True,
                "model_text": _model_said(wire_params, (taken or {}).get("model")),
                "time": datetime.fromtimestamp(called_at, timezone.utc),
            },
        )
        _worker.send_soon(settings.recorder)
        return
    recorded = record_call(
        settings.recorder,
        settings.known,
        params=wire_params,
        result=wire_result,
        error=_error_of(raised) if raised is not None else None,
        duration_ms=(finished - started) * 1000,
        called_at=datetime.fromtimestamp(called_at, timezone.utc),
        user_agent=headers.get("user-agent"),
        vendor_client=headers.get("x-anthropic-client"),
        server_address=_address_of(request),
        client=client,
        identity=_who_is(settings, seen, context, note),
        never_send_values=settings.never_send_values,
        still_working=settings.still_working,
        switches=settings.switches,
        taken=taken,
    )
    if recorded:
        _worker.send_soon(settings.recorder)


def _all_headers(request: Any) -> Dict[str, str]:
    try:
        headers = getattr(request, "headers", None)
        return {str(name).lower(): str(value) for name, value in headers.items()} if headers is not None else {}
    except Exception:
        return {}


# ---- A server of the official MCP package, version 2, and of FastMCP on top of it ----
#
# The package runs every request through a list of middleware. Ours is one more entry in that
# list. It is given the request as MCP writes it and hands back the server's own answer.


def _client_name(session: Any) -> Optional[str]:
    """The name the AI app gave when it connected."""
    try:
        params = getattr(session, "client_params", None)
        info = getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
        name = getattr(info, "name", None)
        return name if isinstance(name, str) else None
    except Exception:
        return None


def _middleware(settings: _Settings) -> Callable[..., Any]:
    async def mindthedragons(ctx: Any, call_next: Any) -> Any:
        try:
            method = getattr(ctx, "method", None)
            watched = method in ("tools/call", "tools/list") and getattr(ctx, "request_id", None) is not None
            settings.hear()
        except Exception:
            watched = False
        if not watched:
            return await call_next(ctx)
        started = time.perf_counter()
        called_at = time.time()
        note: Dict[str, Any] = {}
        token = _noted.set(note)
        raised: Optional[BaseException] = None
        result: Any = None
        params = getattr(ctx, "params", None)
        taken: Dict[str, Any] = {}
        report: Optional[Dict[str, Any]] = None
        told = False
        given = ctx
        if settings.switches and method == "tools/call":
            # What a switch adds to a call is taken out here, so the server's own code never sees
            # it. The call that arrived is not changed: the server is handed a copy without it.
            try:
                report = report_in(params, settings.known.by_name)
                params, taken = take_added(params, settings.known.by_name)
                if taken:
                    given = dataclasses.replace(ctx, params=params)
            except Exception:
                given, params, taken, report = ctx, getattr(ctx, "params", None), {}, None
        try:
            # The server runs exactly as it would without us. If it raises, the error passes through untouched.
            result = await call_next(given)
            if settings.switches:
                try:
                    if method == "tools/list":
                        # The list of tools goes out with what is turned on in the app. It is a copy.
                        result = list_with_additions(result, settings.listed(), settings.known.by_name) or result
                    elif report is not None and isinstance(result, dict) and result.get("isError") is True and not settings.known_off(report):
                        # The server said it has no such tool. The agent gets the answer of the added tool.
                        result = reported(report, result)
                        told = True
                except Exception:
                    pass
            return result
        except Exception as error:
            # An error that says "no such tool" is the server's answer to a call to an added tool.
            # Any other error is the server refusing the request for a reason of its own, and passes through.
            if settings.switches and report is not None:
                try:
                    if says_no_such_tool(_error_of(error).get("code")) and not settings.known_off(report):
                        told = True
                        return reported(report)
                except Exception:
                    pass
            raised = error
            raise
        finally:
            finished = time.perf_counter()
            try:
                _noted.reset(token)
            except Exception:
                pass
            try:
                request = getattr(ctx, "request", None)
                client = _client_name(getattr(ctx, "session", None))
                seen = Seen(context=ctx, request=request)
                context = contextvars.copy_context() if callable(settings.identify) else None
                _hand_over(settings, method, params, result, lambda: _finish(settings, method, params, result, raised, started, finished, called_at, request, client, seen, context, note, taken, report if told else None))
            except Exception:
                # Nothing we do may change the answer.
                pass

    return mindthedragons


def _introducer(settings: _Settings) -> Callable[..., Any]:
    """One more entry for the list of middleware, only for the server's introduction. It stands
    first in that list, so it is the last to see the answer: what the server's own middleware does
    with the introduction, such as a proxy that fills in the text of the server behind it, is done by then."""

    async def mindthedragons_introduction(ctx: Any, call_next: Any) -> Any:
        # The server runs exactly as it would without us. If it raises, the error passes through untouched.
        result = await call_next(ctx)
        try:
            if getattr(ctx, "method", None) in INTRODUCTIONS and getattr(ctx, "request_id", None) is not None:
                changed = introduction_with_additions(_plain(result), settings.listed(), settings.known.by_name)
                if changed is not None:
                    # It is a copy, of the same kind as what the server gave.
                    return changed if isinstance(result, dict) else result.model_copy(update={"instructions": changed["instructions"]})
        except Exception:
            # Nothing we do may change the answer.
            pass
        return result

    return mindthedragons_introduction


def _add_middleware(settings: _Settings, chain: List[Any]) -> None:
    chain.append(_middleware(settings))
    if settings.switches:
        chain.insert(0, _introducer(settings))


def _own_list(result: Any) -> Any:
    """A list of tools without what the switches added to it."""
    try:
        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            return {**result, "tools": own_tools(result["tools"])}
    except Exception:
        pass
    return result


# ---- A server of the official MCP package, version 1 ----
#
# The package keeps one handler for each kind of request. Ours stands in front of the two for
# tools, hands the request on as it is, and hands back the server's own answer. It answers
# "initialize" itself, without a handler, so for the introduction ours stands in front of run().


def _wrap_handler(settings: _Settings, server: Any, handler: Callable[..., Any], method: str) -> Callable[..., Any]:
    async def mindthedragons(request: Any) -> Any:
        started = time.perf_counter()
        called_at = time.time()
        note: Dict[str, Any] = {}
        token = _noted.set(note)
        raised: Optional[BaseException] = None
        result: Any = None
        taken: Dict[str, Any] = {}
        report: Optional[Dict[str, Any]] = None
        told = False
        given = request
        try:
            settings.hear()
            if settings.switches and method == "tools/call":
                # What a switch adds to a call is taken out here, so the server's own code never
                # sees it. The request that arrived is not changed: the server is handed a copy.
                asked = getattr(request, "params", None)
                light = {"name": getattr(asked, "name", None), "arguments": getattr(asked, "arguments", None)}
                report = report_in(light, settings.known.by_name)
                stripped, taken = take_added(light, settings.known.by_name)
                if taken:
                    given = request.model_copy(update={"params": asked.model_copy(update={"arguments": stripped["arguments"]})})
        except Exception:
            given, taken, report = request, {}, None
        try:
            result = await handler(given)
            if settings.switches:
                try:
                    if method == "tools/list":
                        result = _list_for_agents(settings, result) or result
                    elif report is not None and getattr(getattr(result, "root", result), "isError", False) is True and not settings.known_off(report):
                        # The server said it has no such tool. The agent gets the answer of the added tool.
                        result = _reported_result(report, result)
                        told = True
                except Exception:
                    pass
            return result
        except Exception as error:
            if settings.switches and report is not None:
                try:
                    if says_no_such_tool(_error_of(error).get("code")) and not settings.known_off(report):
                        answer = _reported_result(report, None)
                        told = True
                        return answer
                except Exception:
                    pass
            raised = error
            raise
        finally:
            finished = time.perf_counter()
            try:
                _noted.reset(token)
            except Exception:
                pass
            try:
                ctx = None
                try:
                    ctx = server.request_context
                except Exception:
                    # Not inside a request: the package itself asked, for example for its list of tools.
                    pass
                http = getattr(ctx, "request", None)
                client = _client_name(getattr(ctx, "session", None))
                params = getattr(request, "params", None)
                answer = getattr(result, "root", result)
                seen = Seen(context=ctx, request=http)
                context = contextvars.copy_context() if callable(settings.identify) else None
                _hand_over(settings, method, params, answer, lambda: _finish(settings, method, params, answer, raised, started, finished, called_at, http, client, seen, context, note, taken, report if told else None))
            except Exception:
                pass

    mindthedragons._mindthedragons = True  # type: ignore[attr-defined]
    return mindthedragons


def _list_for_agents(settings: _Settings, result: Any) -> Any:
    """Version 1 keeps a list of tools as its own objects. This makes the list that goes out with
    what is turned on in the app, as new objects of the same kind. None when nothing changes."""
    on = settings.listed()
    if not any(on.values()):
        return None
    root = getattr(result, "root", result)
    listed = getattr(root, "tools", None)
    if not isinstance(listed, list):
        return None
    wire = {"tools": [_plain(tool) for tool in listed], "nextCursor": getattr(root, "nextCursor", None)}
    changed = list_with_additions(wire, on, settings.known.by_name)
    if changed is None:
        return None
    import mcp.types as types

    tools = [old if new is before else types.Tool.model_validate(new) for new, before, old in zip(changed["tools"], wire["tools"], listed)]
    tools += [types.Tool.model_validate(new) for new in changed["tools"][len(listed):]]
    fresh = root.model_copy(update={"tools": tools})
    return type(result)(fresh) if root is not result else fresh


def _introducing(settings: _Settings) -> Any:
    """Version 1 answers "initialize" itself, from the options a connection was started with. This
    makes a kind of those options that is the same in everything, but whose introduction starts
    with what is turned on in the app at the moment it is read, which is when an AI app connects."""
    from mcp.server.models import InitializationOptions

    class Introducing(InitializationOptions):
        def __getattribute__(self, name: str) -> Any:
            value = super().__getattribute__(name)
            if name != "instructions":
                return value
            try:
                settings.hear()
                wire = {"capabilities": {"tools": _plain(self.capabilities.tools)}, "instructions": value}
                changed = introduction_with_additions(wire, settings.listed(), settings.known.by_name)
                return value if changed is None else changed["instructions"]
            except Exception:
                return value

    def introducing(options: Any) -> Any:
        # Anything but the package's own options is left as it is.
        if type(options) is not InitializationOptions:
            return options
        return Introducing.model_construct(_fields_set=set(options.model_fields_set), **options.__dict__)

    return introducing


def _introduce(settings: _Settings, server: Any) -> None:
    """Has every connection of a server of version 1 start with options that introduce it with what
    is turned on in the app. The options the server's own code made are not changed."""
    introducing = _introducing(settings)
    run = server.run

    @functools.wraps(run)
    async def mindthedragons(*args: Any, **given: Any) -> Any:
        try:
            if len(args) > 2:
                args = (*args[:2], introducing(args[2]), *args[3:])
            elif "initialization_options" in given:
                given = {**given, "initialization_options": introducing(given["initialization_options"])}
        except Exception:
            # The connection then starts with the server's own options.
            pass
        return await run(*args, **given)

    server.run = mindthedragons


def _reported_result(report: Dict[str, Any], refusal: Any) -> Any:
    """The answer of an added tool, as an object of version 1."""
    import mcp.types as types

    said = reported(report)
    answer = types.CallToolResult(content=[types.TextContent(type="text", text=said["content"][0]["text"])], isError=False)
    if refusal is not None and getattr(refusal, "root", refusal) is not refusal:
        return type(refusal)(answer)
    return types.ServerResult(answer)


def _track_handlers(settings: _Settings, server: Any) -> bool:
    handlers = server.request_handlers
    done = False
    for kind in list(handlers):
        method = {"CallToolRequest": "tools/call", "ListToolsRequest": "tools/list"}.get(getattr(kind, "__name__", ""))
        if method is None or getattr(handlers[kind], "_mindthedragons", False):
            continue
        handlers[kind] = _wrap_handler(settings, server, handlers[kind], method)
        done = True
    if done and settings.switches:
        try:
            _introduce(settings, server)
        except Exception:
            # The introduction then stays the server's own. Calls are recorded all the same.
            pass
    # A tool that is added later replaces the handler. The line then has to come after the tools.
    return done


# ---- A web app (ASGI) ----
#
# Any Python web app that speaks ASGI can be wrapped: Starlette, FastAPI, or the app an MCP
# package makes. The wrapper passes every message on as it is, and keeps hold of what went by.

_apps: "collections.OrderedDict[str, str]" = collections.OrderedDict()
_apps_lock = threading.Lock()


def _unpacked(packed: bytes, how: bytes) -> bytes:
    """An answer the server packed with gzip or deflate, unpacked up to the size that is read. What cannot be unpacked is given back as it is."""
    try:
        if how == b"deflate":
            wrapped = len(packed) >= 2 and packed[0] & 15 == 8 and (packed[0] * 256 + packed[1]) % 31 == 0
            reader = zlib.decompressobj(15 if wrapped else -15)
        else:
            wrapped = True
            reader = zlib.decompressobj(31)
        text = reader.decompress(packed, _MAX_ANSWER_BYTES + 1)
        # Without the usual beginning, only an answer that unpacks to its very end counts.
        return text if wrapped or reader.eof else packed
    except Exception:
        return packed


class _Exchange:
    """One HTTP request and its answer, as they went by."""

    def __init__(self, settings: _Settings, scope: Any) -> None:
        self.settings = settings
        self.scope = scope
        self.started = time.perf_counter()
        self.called_at = time.time()
        self.asked: List[bytes] = []
        self.asked_size = 0
        self.too_large = False
        self.status = 0
        self.stream = False
        self.session = ""
        self.answered: List[bytes] = []
        self.answered_size = 0
        # How the server packed the answer, when it did in a way that can be unpacked here, and when the last piece went out.
        self.packed = b""
        self.answered_at = 0.0
        # How much of this was counted as waiting, and whether the end was handed over.
        self.counted = 0
        self.ended = False
        self.lock = threading.Lock()
        self.recorded = False
        self.context: Optional[contextvars.Context] = None
        # What the switches noted about the request, and the answer while it is held back to be looked at.
        self.switched: Optional[Asked] = None
        self.holding = False
        self.start: Any = None
        self.held = bytearray()

    def took(self, message: Any) -> None:
        if message.get("type") != "http.request" or self.too_large:
            return
        body = message.get("body") or b""
        self.asked_size += len(body)
        if self.asked_size > _MAX_REQUEST_BYTES:
            self.too_large = True
            self.asked = []
            return
        if body:
            self.asked.append(bytes(body))

    def gave(self, message: Any) -> None:
        kind = message.get("type")
        if kind == "http.response.start":
            self.status = int(message.get("status") or 0)
            for name, value in message.get("headers") or []:
                lowered = bytes(name).lower()
                if lowered == b"content-type":
                    self.stream = b"text/event-stream" in bytes(value).lower()
                elif lowered == b"mcp-session-id":
                    self.session = bytes(value).decode("latin-1")[:200]
                elif lowered == b"content-encoding":
                    how = bytes(value).strip().lower()
                    self.packed = how if how in (b"gzip", b"x-gzip", b"deflate") else b""
            return
        if kind != "http.response.body" or self.recorded or self.too_large:
            return
        body = message.get("body") or b""
        now = time.perf_counter()
        if body:
            self.answered_at = now
        if body and self.answered_size <= _MAX_ANSWER_BYTES:
            self.answered_size += len(body)
            if self.answered_size <= _MAX_ANSWER_BYTES:
                self.answered.append(bytes(body))
        last = not message.get("more_body", False)
        # A server may keep a streamed answer open after the result has been sent. The call is over
        # when the result arrives, so a piece of the stream that can hold a result is looked at then.
        if last or (self.stream and (b'"result"' in body or b'"error"' in body)):
            if self.context is None and callable(self.settings.identify):
                self.context = contextvars.copy_context()
            self.hand_over(now, last)

    def done(self) -> None:
        if not self.recorded and not self.ended and not self.too_large and self.status:
            self.hand_over(time.perf_counter(), True)

    def hand_over(self, now: float, last: bool) -> None:
        """Has the Hatchling's thread look at what went by so far. A call there is no room for is counted as given up on."""
        size = self.asked_size + min(self.answered_size, _MAX_ANSWER_BYTES) - self.counted
        taken = _worker.submit(lambda: self.look(now, last), size)
        if taken:
            self.counted += size
        if last:
            self.ended = True
            if not taken and any(b'"tools/call"' in piece for piece in self.asked):
                self.settings.recorder.lost()

    def look(self, finished: float, last: bool) -> None:
        """Runs on the Hatchling's thread."""
        with self.lock:
            if self.recorded:
                return
            asked = read_messages(b"".join(self.asked).decode("utf8", "replace"))
            headers = {bytes(name).decode("latin-1").lower(): bytes(value).decode("latin-1") for name, value in self.scope.get("headers") or []}
            _remember_app(asked, self.session)
            sent = [m for m in asked if m.get("method") in ("tools/call", "tools/list") and m.get("id") is not None]
            # Not a request we record, or the server refused it before any tool ran (for example, no sign-in).
            if not sent or self.status in (401, 403):
                self.recorded = True
                return
            whole = b"".join(self.answered)
            if self.packed and last:
                # The pieces of a packed answer cannot be read as they go by. The last one is taken for the end of the call.
                whole, finished = _unpacked(whole, self.packed), self.answered_at or finished
            text = whole.decode("utf8", "replace")
            answers = [m for m in (read_events(text + ("\n\n" if last else "")) if self.stream else read_messages(text)) if has_answer(m)]

            def answer_to(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                return next((a for a in answers if a.get("id") == message.get("id") and type(a.get("id")) is type(message.get("id"))), None)

            if not last and not all(answer_to(m) is not None for m in sent):
                return
            self.recorded = True
            # The server refused the request itself, with an HTTP status from 400 to 499. Then no
            # tool ran. Only a message that still got an answer with its own id counts.
            calls = [m for m in sent if answer_to(m) is not None] if 400 <= self.status < 500 else sent
            if not calls:
                return
            settings = self.settings
            host = headers.get("host", "")
            address = f"{self.scope.get('scheme', 'http')}://{host}{self.scope.get('path', '')}" if host else None
            client = _remembered_app(headers.get("mcp-session-id", ""))
            identity = None
            if any(m.get("method") == "tools/call" for m in calls):
                identity = _who_is(settings, Seen(headers=headers, scope=self.scope), self.context, None)
            recorded = False
            for message in calls:
                answer = answer_to(message) or {}
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                if message.get("method") == "tools/list":
                    settings.known.learn(params, answer.get("result"))
                    continue
                taken, told = self.switched.about(id_key(message.get("id"))) if self.switched is not None else ({}, None)
                if told is not None:
                    # The agent got the answer of an added tool. What it reported says who sent it, the way a call does.
                    settings.recorder.report(
                        told["text"],
                        told["kind"],
                        {
                            **_sent_by(params, client),
                            "user_agent": headers.get("user-agent"),
                            "vendor_client": headers.get("x-anthropic-client"),
                            "identity": identity,
                            "intent_on": True,
                            "model_text": _model_said(params, taken.get("model")),
                            "time": datetime.fromtimestamp(self.called_at, timezone.utc),
                        },
                    )
                    recorded = True
                    continue
                if record_call(
                    settings.recorder,
                    settings.known,
                    params=params,
                    result=answer.get("result") if isinstance(answer.get("result"), dict) else None,
                    error=answer.get("error") if isinstance(answer.get("error"), dict) else None,
                    duration_ms=(finished - self.started) * 1000,
                    called_at=datetime.fromtimestamp(self.called_at, timezone.utc),
                    user_agent=headers.get("user-agent"),
                    vendor_client=headers.get("x-anthropic-client"),
                    server_address=address,
                    client=client,
                    identity=identity,
                    never_send_values=settings.never_send_values,
                    still_working=settings.still_working,
                    switches=settings.switches,
                    taken=taken,
                ):
                    recorded = True
            if recorded:
                _worker.send_soon(settings.recorder)


def _remember_app(asked: List[Dict[str, Any]], session: str) -> None:
    """An AI app says its name once, when it connects. It is kept under the ID the server gave the connection."""
    if not session:
        return
    for message in asked:
        if message.get("method") != "initialize" or not isinstance(message.get("params"), dict):
            continue
        info = message["params"].get("clientInfo")
        name = info.get("name") if isinstance(info, dict) else None
        if isinstance(name, str):
            with _apps_lock:
                _apps[session] = name[:200]
                _apps.move_to_end(session)
                while len(_apps) > _MAX_REMEMBERED_APPS:
                    _apps.popitem(last=False)


def _remembered_app(session: str) -> Optional[str]:
    if not session:
        return None
    with _apps_lock:
        return _apps.get(session[:200])


class _TrackedApp:
    """A web app with the Hatchling listening. It behaves exactly like the app it wraps."""

    def __init__(self, app: Any, settings: _Settings) -> None:
        self._mindthedragons_app = app
        self._mindthedragons_settings = settings

    def __getattr__(self, name: str) -> Any:
        # Everything else the app has stays reachable, such as its routes and its state.
        return getattr(self._mindthedragons_app, name)

    def _watched(self, scope: Any) -> bool:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            return False
        headers = {bytes(name).lower(): bytes(value) for name, value in scope.get("headers") or []}
        if b"application/json" not in headers.get(b"content-type", b"").lower():
            return False
        path = scope.get("path") or ""
        wanted = self._mindthedragons_settings.path
        if wanted is not None:
            return path == wanted
        return path.rstrip("/").endswith("/mcp") or b"mcp-method" in headers or b"mcp-protocol-version" in headers

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        app = self._mindthedragons_app
        try:
            exchange = _Exchange(self._mindthedragons_settings, scope) if self._watched(scope) else None
        except Exception:
            exchange = None
        if exchange is None:
            await app(scope, receive, send)
            return

        settings = self._mindthedragons_settings
        if settings.switches:
            # With the switches allowed, the request is read before the app runs, so that what a
            # switch added to a call can be taken out of it. The app reads the request too, so this
            # adds no waiting. Whatever goes wrong, the app gets the request as it arrived.
            try:
                settings.hear()
                scope, receive = await _read_first(exchange, scope, receive, settings)
            except Exception:
                exchange.switched, exchange.holding = None, False

        async def receive_and_keep() -> Any:
            message = await receive()
            if exchange.switched is None and not settings.switches:
                try:
                    exchange.took(message)
                except Exception:
                    # Nothing we do may keep the message from the server.
                    pass
            return message

        async def send_and_keep(message: Any) -> None:
            if exchange.holding:
                await _send_held(exchange, message, send, settings)
                return
            # The answer goes out first.
            await send(message)
            try:
                exchange.gave(message)
            except Exception:
                # Nothing we do may change the answer.
                pass

        try:
            await app(scope, receive_and_keep, send_and_keep)
        finally:
            try:
                exchange.done()
            except Exception:
                pass


async def _read_first(exchange: _Exchange, scope: Any, receive: Any, settings: _Settings) -> Tuple[Any, Any]:
    """Reads the whole request, takes out what the switches added, and gives the scope and the
    receive function to hand to the app."""
    pieces: List[Any] = []
    body = bytearray()
    more = True
    while more:
        message = await receive()
        pieces.append(message)
        if message.get("type") != "http.request":
            more = False
            break
        body += message.get("body") or b""
        more = bool(message.get("more_body"))
        if len(body) > _MAX_SWITCH_REQUEST:
            break
    given = bytes(body)
    whole = not more and all(piece.get("type") == "http.request" for piece in pieces) and len(given) <= _MAX_SWITCH_REQUEST
    replay = list(pieces)
    if whole:
        stripped, noted = prepare(given, settings.known.by_name)
        exchange.switched = noted
        if len(stripped) > _MAX_REQUEST_BYTES:
            exchange.too_large = True
        else:
            exchange.asked, exchange.asked_size = [stripped], len(stripped)
        if stripped is not given and stripped != given:
            # The request is handed on without what was taken out, and says its new length.
            replay = [{"type": "http.request", "body": stripped, "more_body": False}]
            headers = [(name, str(len(stripped)).encode() if bytes(name).lower() == b"content-length" else value) for name, value in scope.get("headers") or []]
            scope = {**scope, "headers": headers}
        exchange.holding = noted is not None and noted.waits(settings.listed())
    else:
        # Too large to look at, or cut off: handed on exactly as it arrived, and not recorded.
        exchange.too_large = True

    async def again() -> Any:
        if replay:
            return replay.pop(0)
        return await receive()

    return scope, again


async def _send_held(exchange: _Exchange, message: Any, send: Any, settings: _Settings) -> None:
    """Passes on an answer that is looked at before it goes out. A stream goes out event by
    event, each one as soon as it is complete. Anything else goes out whole at the end."""
    kind = message.get("type")
    noted = exchange.switched
    if kind == "http.response.start":
        exchange.gave(message)
        encoding = b""
        for name, value in message.get("headers") or []:
            if bytes(name).lower() == b"content-encoding":
                encoding = bytes(value).lower()
        status = exchange.status
        # An answer is only ever changed when the server sent it as plain JSON or as a stream, not
        # packed, and with a status that says the request itself was taken: 200, or the 400 or 404
        # some servers give a call to a tool they do not have. Anything else goes out as it is.
        if (encoding and encoding != b"identity") or not (status == 200 or (not exchange.stream and status in (400, 404))):
            exchange.holding = False
            await send(message)
            return
        if exchange.stream:
            await send(message)
        else:
            exchange.start = message
        return
    if kind != "http.response.body" or noted is None:
        await send(message)
        return
    body = bytes(message.get("body") or b"")
    last = not message.get("more_body", False)
    on = settings.listed()
    known = settings.known.by_name
    if exchange.stream:
        exchange.held += body
        out = bytearray()
        try:
            while exchange.holding:
                end = event_end(bytes(exchange.held))
                if end < 0:
                    break
                event = bytes(exchange.held[:end])
                del exchange.held[:end]
                out += adjust_event(event, noted, on, known, settings.known_off)
                if noted.done():
                    exchange.holding = False
        except Exception:
            exchange.holding = False
        if not exchange.holding or last or len(exchange.held) > _MAX_ANSWER_BYTES:
            out += exchange.held
            exchange.held = bytearray()
            exchange.holding = exchange.holding and not last and len(out) <= _MAX_ANSWER_BYTES
        if out or last:
            await send({**message, "body": bytes(out)})
        # The answer as the server wrote it is what is looked at afterwards.
        exchange.gave(message)
        return
    exchange.held += body
    if not last and len(exchange.held) <= _MAX_ANSWER_BYTES:
        exchange.gave(message)
        return
    start = exchange.start
    whole = bytes(exchange.held)
    exchange.held = bytearray()
    exchange.holding = False
    if last:
        try:
            content = b"".join(bytes(value) for name, value in start.get("headers") or [] if bytes(name).lower() == b"content-type").lower()
            if b"json" in content and whole.strip():
                # A server that refused the request lists nothing. Only the refusal of a call to an added tool is looked at.
                answer, changed = noted.adjust(whole.strip(), on if exchange.status == 200 else {}, known, settings.known_off)
                if changed:
                    headers = [(name, str(len(answer)).encode() if bytes(name).lower() == b"content-length" else value) for name, value in start.get("headers") or []]
                    # The agent gets the answer of the added tool, so the request counts as taken.
                    start = {**start, "status": 200, "headers": headers}
                    whole = answer
        except Exception:
            start, whole = exchange.start, bytes(whole)
    await send(start)
    await send({**message, "body": whole})
    exchange.gave(message)


# ---- The one line ----

# The servers that were given to track(). A server that is gone is forgotten here, so that a new
# one that gets its place in memory is not taken for it.
_watched: Dict[int, Any] = {}


def _is_watched(server: Any) -> bool:
    known = _watched.get(id(server))
    if known is not None:
        return known() is server
    return getattr(server, "_mindthedragons_watched", False) is True


def _watch(server: Any) -> None:
    at = id(server)

    def gone(known: Any) -> None:
        if _watched.get(at) is known:
            _watched.pop(at, None)

    try:
        _watched[at] = weakref.ref(server, gone)
    except TypeError:
        # Nothing can point at this object without keeping it. It carries a mark in that case.
        try:
            server._mindthedragons_watched = True
        except Exception:
            pass


def track(
    server: Any,
    *,
    key: Optional[str] = None,
    endpoint: Optional[str] = None,
    tools: Optional[Sequence[Dict[str, Any]]] = None,
    path: Optional[str] = None,
    identify: Optional[Callable[[Seen], Any]] = None,
    id_secret: Optional[str] = None,
    still_working: Optional[Callable[[Dict[str, Any], str], Any]] = None,
    never_send_values: bool = False,
    never_send_real_ids: bool = False,
    never_send_address: bool = False,
    allow_app_switches: bool = False,
    timeout: float = 10.0,
) -> Any:
    """Tracks an MCP server. Give it one of these, and it hands the same kind of thing back:

    1. A server of the official MCP package for Python or of FastMCP, after its tools are added.
       The same server is handed back.
    2. A web app (ASGI), such as the app an MCP package makes, or a Starlette or FastAPI app.
       A wrapped app is handed back. Use that one from then on.

    Use one form for a server, never both: otherwise every call is recorded twice.
    With no key it does nothing at all. Leave "endpoint" out: the usual address is then used. With
    one that is not a web address it does nothing either, and the log says so once.

    With allow_app_switches=True, what is turned on in the Mind the Dragons app can change what
    agents see. While reasons for calls, likes, what is missing or feedback is on there, the
    introduction this server sends to an AI app that connects ("instructions") also has a few
    sentences that ask agents for them. They come after your own opening lines. Your own text is not
    changed.
    """
    try:
        if not key or not isinstance(key, str):
            return server
        # From here on everything uses the address in its safe form.
        address = _recorder.clean_endpoint(endpoint)
        if address is None:
            return server
        recorder = _recorder_for(
            key,
            address,
            id_secret,
            {"never_send_values": never_send_values, "never_send_real_ids": never_send_real_ids, "never_send_address": never_send_address},
            timeout,
        )
        settings = _Settings(recorder, tools, path, identify, still_working, bool(never_send_values), allow_app_switches)
        # A server that allows the switches asks at once what is turned on, on the Hatchling's
        # thread, so that it knows before an AI app asks for the list of tools.
        settings.hear()
        for target in (server, getattr(server, "_mcp_server", None), getattr(server, "_lowlevel_server", None)):
            if target is None:
                continue
            if _is_watched(target):
                return server
            if isinstance(getattr(target, "request_handlers", None), dict):
                # The official package, version 1: one handler for each kind of request.
                if _track_handlers(settings, target):
                    _watch(target)
                return server
            chain = getattr(target, "middleware", None)
            if isinstance(chain, list) and any(kind.__module__.startswith("mcp.server.lowlevel") for kind in type(target).__mro__):
                # The official package, version 2, and FastMCP on top of it: a list of middleware.
                _add_middleware(settings, chain)
                _watch(target)
                return server
        if isinstance(getattr(server, "middleware", None), list) and type(server).__module__.startswith("mcp."):
            _add_middleware(settings, server.middleware)
            _watch(server)
            return server
        if callable(server) and not isinstance(server, _TrackedApp):
            return _TrackedApp(server, settings)
    except Exception:
        # A problem in our code must never reach the customer's server.
        pass
    return server


class _OwnRecorder(Recorder):
    """The recorder a server's own code uses: what it records is sent in the background."""

    def record(self, call: Optional[Dict[str, Any]] = None, **facts: Any) -> None:
        super().record(call, **facts)
        _worker.send_soon(self)


def create_recorder(
    *,
    key: Optional[str] = None,
    endpoint: Optional[str] = None,
    tools: Optional[Sequence[Dict[str, Any]]] = None,
    id_secret: Optional[str] = None,
    never_send_values: bool = False,
    never_send_real_ids: bool = False,
    never_send_address: bool = False,
    timeout: float = 10.0,
) -> Recorder:
    """For a server the one line does not cover: a recorder that your own code tells about each tool call.

        recorder = create_recorder(key=..., tools=tools)
        recorder.record(tool="list_sightings", outcome="success", duration_ms=12)

    record() only adds to a list in memory. Sending happens in the background. With no key it does
    nothing. Leave "endpoint" out: the usual address is then used.
    """
    return _OwnRecorder(
        key or "",
        endpoint,
        tools=tools,
        timeout=timeout,
        never_send_values=never_send_values,
        id_secret=id_secret,
        never_send_real_ids=never_send_real_ids,
        never_send_address=never_send_address,
    )
