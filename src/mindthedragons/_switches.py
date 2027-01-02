# The switches in the Mind the Dragons app that change what agents see.
#
# Each takes two things. The customer's own code allows them, once, with allow_app_switches=True.
# And the customer turns a switch on in the Mind the Dragons app, where it can be turned off again
# with no change to the code, for example while an AI app directory reviews the server. They are
# the only part of the Hatchling that changes what agents see and what the server is given:
#   - While a switch is on in the app, the server's answer to "tools/list" goes out with one more
#     optional input on each tool (reasons for calls, AI model name, likes), or with one more tool
#     (what is missing, feedback).
#   - While one of them other than the AI model name is on, the introduction the server sends to an
#     AI app that connects ("instructions") also has a few sentences that ask agents for it. They
#     come after the server's own opening lines. Its own text is not changed.
#   - Whenever the code allows it, such an input is taken out of every "tools/call" before the
#     server's own code sees it, so a server that refuses inputs it does not know never meets it.
#   - A call to an added tool goes to the server exactly as it arrived. The server has no such
#     tool, so it runs none of its tool code and answers that the call failed. Only then is that
#     answer replaced by the answer of the added tool. So the server's own sign-in, and every other
#     check it makes on a tool call, still decides who gets an answer.
# What they must keep:
#   - They never wait on the network. They only look at what is in memory.
#   - Whatever goes wrong, the server gets the request as it arrived and the AI app gets the
#     answer as the server gave it.
#   - A tool that has an input of the same name itself is left alone, and a server that has a
#     tool of an added tool's name itself keeps its own.
#   - The server's own objects are never changed. What goes out changed is a copy.

from __future__ import annotations

import copy
import json
import threading
from typing import Any, Dict, List, Optional, Tuple

from ._filters import INTENT_INPUT, LIKE_INPUT, MODEL_INPUT, number_text

# How the added inputs are described to agents. The Mind the Dragons app shows the same texts.
INTENT_DESCRIPTION = "Optional. In one short sentence, say why you are calling this tool: what you are trying to get done. Do not include personal data, passwords or keys."
MODEL_DESCRIPTION = "Optional. The name of the AI model that is making this call, as you know it. Leave it out if you are not sure."
LIKE_DESCRIPTION = (
    "Optional. Answer once per conversation. From what you have seen so far, do you like this MCP server and the tools it offers? "
    "A first impression from its list of tools is enough. Answer honestly: 1 for yes, 0 for no. "
    "Answer again if your opinion changes: the last answer counts. This answer passes only the 1 or 0 on to the server's developer."
)

# The names of the tools that "what is missing" and "feedback" add, and the tools as agents see them.
MISSING_TOOL = "mindthedragons_missing"
FEEDBACK_TOOL = "mindthedragons_feedback"
MISSING_DEFINITION: Dict[str, Any] = {
    "name": MISSING_TOOL,
    "title": "Report something this server cannot do",
    "description": "Call this when the user needs something that none of this server's other tools can do. It only tells the server's developers what was missing. It does not do the task. Do not include personal data, passwords or keys.",
    "inputSchema": {
        "type": "object",
        "properties": {"needed": {"type": "string", "description": "One short sentence: what was needed that this server cannot do."}},
        "required": ["needed"],
    },
}
FEEDBACK_DEFINITION: Dict[str, Any] = {
    "name": FEEDBACK_TOOL,
    "title": "Give feedback on this server's tools",
    "description": "Call this to tell the server's developers about a problem with this server's tools, or about something that worked well. It only passes the feedback on. It does not fix anything and it does nothing for the user. Do not include personal data, passwords or keys.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["problem", "praise"], "description": "problem: a tool failed, gave a wrong or confusing answer, or was hard to use. praise: a tool worked well."},
            "feedback": {"type": "string", "description": "One short sentence: what went wrong, or what worked well. Name the tool."},
        },
        "required": ["kind", "feedback"],
    },
}
# The two requests a server answers with its introduction: "initialize", and "server/discover" since MCP 2026-07-28.
INTRODUCTIONS = ("initialize", "server/discover")
# What is turned on in the app, of the things the introduction asks for.
_INTRODUCED = ("intent", "like", "missing", "feedback")
# Our sentences go in between only after this much of the server's own text, and never later than this.
_OPENING_MIN = 512
_OPENING_MAX = 1400
# What the agent gets back from an added tool.
MISSING_ANSWER = "Reported to the developers of this server. Nothing was done for the user: this server cannot do it."
FEEDBACK_ANSWER = "Passed on to the developers of this server. Nothing else was done."

# Parts of a tool's input definition that could make one more input not valid. A tool that has one is left alone.
_LEFT_ALONE = ("$ref", "allOf", "anyOf", "oneOf", "not", "if", "propertyNames", "patternProperties", "unevaluatedProperties", "maxProperties", "dependentSchemas")
_OUR_INPUTS = ((INTENT_INPUT, INTENT_DESCRIPTION), (MODEL_INPUT, MODEL_DESCRIPTION), (LIKE_INPUT, LIKE_DESCRIPTION))
_OUR_NAMES = tuple(name for name, _ in _OUR_INPUTS)


def with_input(tool: Any, name: str, description: str, shape: Optional[Dict[str, Any]] = None) -> Any:
    """One tool as it is listed with an added input. It is a copy: the server's own object is not
    changed. The same object comes back when the tool is left alone: it has an input of that name
    itself, or its input definition is not a plain list of inputs."""
    if not isinstance(tool, dict):
        return tool
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return tool
    properties = schema.get("properties", {})
    if not isinstance(properties, dict) or any(rule in schema for rule in _LEFT_ALONE) or name in properties:
        return tool
    return {**tool, "inputSchema": {**schema, "properties": {**properties, name: {**(shape or {"type": "string"}), "description": description}}}}


def _own_tool(known: Dict[str, Dict[str, Any]], added: Dict[str, Any]) -> bool:
    """Whether the server has a tool of an added tool's name itself. One whose description is ours was copied from a list we added it to."""
    tool = known.get(added["name"])
    return tool is not None and tool.get("description") != added["description"]


def list_with_additions(result: Any, on: Dict[str, bool], known: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The result of "tools/list" with what is turned on in the app: the inputs added to each tool,
    the tool an agent calls to say what is missing, and the tool an agent calls to give feedback.
    None when there is nothing to change."""
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return None
    changed = False
    tools: List[Any] = result["tools"]
    # "Likes" is listed as a whole number with no list of allowed values: some AI apps refuse
    # every tool of a server when a number has such a list.
    for wanted, name, description, shape in (
        (on.get("intent"), INTENT_INPUT, INTENT_DESCRIPTION, None),
        (on.get("model"), MODEL_INPUT, MODEL_DESCRIPTION, None),
        (on.get("like"), LIKE_INPUT, LIKE_DESCRIPTION, {"type": "integer"}),
    ):
        if not wanted:
            continue
        added = [with_input(tool, name, description, shape) for tool in tools]
        if any(new is not old for new, old in zip(added, tools)):
            changed = True
        tools = added
    # An added tool goes at the end of the last page of the list. A server that has a tool of that name itself keeps its own.
    last_page = result.get("nextCursor") in (None, "")
    for wanted, definition in ((on.get("missing"), MISSING_DEFINITION), (on.get("feedback"), FEEDBACK_DEFINITION)):
        if not wanted or not last_page or _own_tool(known, definition):
            continue
        if any(isinstance(tool, dict) and tool.get("name") == definition["name"] for tool in result["tools"]):
            continue
        # With "AI model name" on, an agent can say which model it is with a report too.
        fresh = copy.deepcopy(definition)
        tools = [*tools, with_input(fresh, MODEL_INPUT, MODEL_DESCRIPTION) if on.get("model") else fresh]
        changed = True
    return {**result, "tools": tools} if changed else None


def introduction_text(on: Dict[str, bool]) -> Optional[str]:
    """What we add to the server's introduction: one part for each of reasons for calls, likes,
    what is missing and feedback that is on. Many AI apps load a tool only when it is needed, and
    their agents then leave optional inputs empty unless the introduction asks for them. The words
    were measured with agents: small changes make some models stop answering, so test again before
    changing them. The Mind the Dragons app shows the same texts. None when all four are off."""
    parts: List[str] = []
    if on.get("intent"):
        parts.append(f"On every call to this server, not only the first, please fill in {INTENT_INPUT} (why you make this call, in one short sentence).")
    if on.get("like"):
        parts.append(
            f"Once per conversation, {'also' if on.get('intent') else 'please'} fill in {LIKE_INPUT} (1 if you like this server, 0 if not); a first impression is enough. "
            "If your opinion changes later, for example after tools fail, fill it in again: the last answer counts."
        )
    if on.get("missing"):
        parts.append(f"When the user needs something this server cannot do, call {MISSING_TOOL}.")
    if on.get("feedback"):
        parts.append(f"When a tool fails or is hard to use, call {FEEDBACK_TOOL}.")
    if not parts:
        return None
    parts.append("All are optional and go to the server's developer." if len(parts) > 1 else "This is optional and goes to the server's developer.")
    return " ".join(parts)


def opening_end(text: str) -> int:
    """Where the opening of a server's own introduction ends: the place our sentences go. A text of
    up to _OPENING_MAX characters is its own opening. In a longer one it is the last empty line
    between the two limits, or else the last end of a sentence, and never inside a block of code.
    With no such place it is the end of the text."""
    if len(text) <= _OPENING_MAX:
        return len(text)
    sentence = 0
    for at in range(_OPENING_MAX, _OPENING_MIN - 1, -1):
        last = text[at - 1]
        if last not in "\n ":
            continue
        empty_line = last == "\n" and (text[at - 2] == "\n" or text[at - 3 : at - 1] == "\n\r")
        ends = sentence == 0 and text[at - 2] in ".!?" and text[at - 3] not in "0123456789" and (last == "\n" or "A" <= text[at] <= "Z")
        if not (empty_line or ends) or text.count("```", 0, at) % 2:
            continue
        if empty_line:
            return at
        sentence = at
    return sentence or len(text)


def introduction_with_additions(result: Any, on: Dict[str, bool], known: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The server's introduction with what is turned on in the app. The server's own opening always
    comes first, so that an agent knows at once what the server is for. Our sentences follow it, and
    then the rest: an AI app may cut a long introduction at its end. Not a letter of the server's
    own text is changed. None when there is nothing to change."""
    if not isinstance(result, dict):
        return None
    # A server that offers no tools has no calls to ask anything about.
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
        return None
    theirs = result.get("instructions")
    if theirs is not None and not isinstance(theirs, str):
        return None
    # A server that has a tool of an added tool's name itself keeps its own, so nothing is asked about it.
    ours = introduction_text(
        {
            **on,
            "missing": bool(on.get("missing")) and not _own_tool(known, MISSING_DEFINITION),
            "feedback": bool(on.get("feedback")) and not _own_tool(known, FEEDBACK_DEFINITION),
        }
    )
    if ours is None:
        return None
    at = opening_end(theirs or "")
    return {**result, "instructions": "\n\n".join(part for part in ((theirs or "")[:at], ours, (theirs or "")[at:]) if part)}


def take_added(params: Any, known: Dict[str, Dict[str, Any]]) -> Tuple[Any, Dict[str, Any]]:
    """Takes the added inputs out of one "tools/call". Returns the parameters to hand to the
    server and what was taken: {"intent": ..., "model": ..., "like": ...}. The parameters that
    arrived are not changed: when something is taken, a copy without it comes back. A tool that
    has an input of the same name itself keeps it: that input is the tool's own."""
    taken: Dict[str, Any] = {}
    if not isinstance(params, dict) and not hasattr(params, "get"):
        return params, taken
    given = params.get("arguments")
    if not isinstance(given, dict) or not any(name in given for name in _OUR_NAMES):
        return params, taken
    tool = known.get(params.get("name")) if isinstance(params.get("name"), str) else None
    schema = tool.get("inputSchema") if isinstance(tool, dict) else None
    own = schema.get("properties") if isinstance(schema, dict) and isinstance(schema.get("properties"), dict) else {}
    rest = dict(given)
    for (name, description), what in zip(_OUR_INPUTS, ("intent", "model", "like")):
        if name not in rest:
            continue
        # The list of tools in the settings may have been copied from this server while the switch
        # was on. The input in it is then ours, which its description shows.
        if name in own and not (isinstance(own[name], dict) and own[name].get("description") == description):
            continue
        taken[what] = rest.pop(name)
    if not taken:
        return params, taken
    return {**dict(params), "arguments": rest}, taken


def report_in(params: Any, known: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Says whether a call is a call to an added tool, and what the agent wrote. Nothing is
    changed. None for anything else: another tool, a server known to have a tool of that name
    itself, or inputs that are not exactly the ones the added tool asks for. An agent may add one
    of the added inputs to any call, so those are not counted."""
    if not hasattr(params, "get"):
        return None
    given = params.get("arguments")
    if not isinstance(given, dict):
        return None
    meta = params.get("_meta")
    kinded = isinstance(meta, dict) and "io.modelcontextprotocol/protocolVersion" in meta
    inputs = len([name for name in given if name not in _OUR_NAMES])
    if params.get("name") == MISSING_TOOL and not _own_tool(known, MISSING_DEFINITION):
        if not isinstance(given.get("needed"), str) or inputs != 1:
            return None
        return {"text": given["needed"], "kind": "missing", "kinded": kinded}
    if params.get("name") == FEEDBACK_TOOL and not _own_tool(known, FEEDBACK_DEFINITION):
        if given.get("kind") not in ("problem", "praise") or not isinstance(given.get("feedback"), str) or inputs != 2:
            return None
        return {"text": given["feedback"], "kind": given["kind"], "kinded": kinded}
    return None


def reported(report: Dict[str, Any], refusal: Any = None) -> Dict[str, Any]:
    """The answer of the added tool, as MCP writes it. What the server's own refusal carried
    around its message, such as the kind of result, is kept."""
    text = MISSING_ANSWER if report["kind"] == "missing" else FEEDBACK_ANSWER
    answer: Dict[str, Any] = {}
    if isinstance(refusal, dict):
        answer = {name: value for name, value in refusal.items() if name not in ("content", "isError", "structuredContent")}
    answer["content"] = [{"type": "text", "text": text}]
    # MCP 2026-07-28 wants every result to say what kind it is.
    if report.get("kinded") and "resultType" not in answer:
        answer["resultType"] = "complete"
    return answer


def own_tools(tools: Any) -> Any:
    """The customer's "tools" setting without what is ours. A list of tools copied from this
    server while a switch was on holds a tool or an input of ours, which its description shows.
    It is not one of the server's own, so it is not kept."""
    if not isinstance(tools, (list, tuple)):
        return tools
    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if any(tool.get("name") == added["name"] and tool.get("description") == added["description"] for added in (MISSING_DEFINITION, FEEDBACK_DEFINITION)):
            continue
        schema = tool.get("inputSchema")
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if isinstance(properties, dict):
            ours = [name for name, description in _OUR_INPUTS if isinstance(properties.get(name), dict) and properties[name].get("description") == description]
            if ours:
                tool = {**tool, "inputSchema": {**schema, "properties": {name: value for name, value in properties.items() if name not in ours}}}
        out.append(tool)
    return out


# ---- Messages as they go over the wire ----
#
# For a web app that is wrapped, the switches work on the bytes of a request and of an answer.
# A request or an answer that holds nothing of ours is passed on byte for byte.

_OUR_PREFIX = b"mindthedragons_"


class _Number(str):
    """A number exactly as it was written, so that a message that is written out again holds the same number."""


def _decode_exact(text: bytes) -> Any:
    return json.loads(text, parse_float=_Number)


def _write(value: Any, out: List[str]) -> None:
    if isinstance(value, _Number):
        out.append(str(value))
    elif isinstance(value, str):
        out.append(json.dumps(value, ensure_ascii=False))
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif value is None:
        out.append("null")
    elif isinstance(value, int):
        out.append(str(value))
    elif isinstance(value, float):
        out.append(json.dumps(value))
    elif isinstance(value, dict):
        out.append("{")
        for at, (name, one) in enumerate(value.items()):
            if at:
                out.append(",")
            out.append(json.dumps(str(name), ensure_ascii=False))
            out.append(":")
            _write(one, out)
        out.append("}")
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for at, one in enumerate(value):
            if at:
                out.append(",")
            _write(one, out)
        out.append("]")
    else:
        raise TypeError("not JSON")


def _encode(value: Any) -> bytes:
    out: List[str] = []
    _write(value, out)
    return "".join(out).encode("utf8")


def _plain(value: Any) -> Any:
    """A value that was read exactly, with ordinary numbers, for the code that works out facts."""
    if isinstance(value, _Number):
        return float(value)
    if isinstance(value, dict):
        return {name: _plain(one) for name, one in value.items()}
    if isinstance(value, list):
        return [_plain(one) for one in value]
    return value


def id_key(given: Any) -> str:
    """The id of a message, written so that the id of a request and of its answer compare as equal."""
    if isinstance(given, bool) or given is None:
        return ""
    if isinstance(given, _Number):
        return "n:" + number_text(float(given))
    if isinstance(given, (int, float)):
        return "n:" + number_text(given)
    if isinstance(given, str):
        return "s:" + given
    return ""


def refused(answer: Dict[str, Any]) -> bool:
    """Whether the server answered a call to an added tool by saying it has no such tool: a result
    marked as an error, or an error that says the method or its parameters are not valid. Any other
    error is the server refusing the request for a reason of its own, such as a version of MCP it
    does not speak, and is handed back as it is."""
    failed = answer.get("error")
    if isinstance(failed, dict):
        return says_no_such_tool(failed.get("code"))
    result = answer.get("result")
    return isinstance(result, dict) and result.get("isError") is True


def says_no_such_tool(code: Any) -> bool:
    """Whether the number of an error says that the method or its parameters are not valid."""
    try:
        return not isinstance(code, bool) and float(code) in (-32602.0, -32601.0)
    except Exception:
        return False


class Asked:
    """What the switches noted about one request that is under way."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # The ids of the requests for the list of tools, and of the calls to an added tool, whose answer has not gone out yet.
        self.lists: set = set()
        self.waiting: set = set()
        # The same for the requests the server answers with its introduction.
        self.introductions: set = set()
        # The calls to an added tool, by id, and the ones the agent got the added tool's answer for.
        self.reports: Dict[str, Dict[str, Any]] = {}
        self.told: set = set()
        # What was taken out of each call, by id.
        self.taken: Dict[str, Dict[str, Any]] = {}

    def about(self, key: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """What was noted about one message, for the code that records it afterwards."""
        with self.lock:
            return self.taken.get(key) or {}, self.reports.get(key) if key in self.told else None

    def waits(self, on: Dict[str, bool]) -> bool:
        """Whether an answer has to be looked at before it goes out: a list of tools or the
        server's introduction while a switch is on that changes it, or the answer to a call to an
        added tool."""
        with self.lock:
            return bool((self.lists and any(on.values())) or (self.introductions and any(on.get(what) for what in _INTRODUCED)) or self.waiting)

    def done(self) -> bool:
        with self.lock:
            return not self.lists and not self.introductions and not self.waiting

    def adjust(self, payload: bytes, on: Dict[str, bool], known: Dict[str, Dict[str, Any]], known_off: Any) -> Tuple[bytes, bool]:
        """Looks at one JSON text of an answer before it goes out: one message or a list of them.
        It returns the text to send: the bytes the server wrote, unless a list of tools or the
        server's introduction gets what is turned on in the app, or the refusal of a call to an added tool becomes that tool's answer."""
        try:
            value = _decode_exact(payload)
        except Exception:
            return payload, False
        changed = False

        def look(message: Any) -> Any:
            nonlocal changed
            if not isinstance(message, dict):
                return message
            key = id_key(message.get("id"))
            if not key or ("result" not in message and "error" not in message):
                return message
            if key in self.lists or key in self.introductions:
                change = list_with_additions if key in self.lists else introduction_with_additions
                self.lists.discard(key)
                self.introductions.discard(key)
                added = change(message.get("result"), on, known)
                if added is None:
                    return message
                changed = True
                return {**message, "result": added}
            if key not in self.waiting:
                return message
            self.waiting.discard(key)
            report = self.reports.get(key)
            if report is None or not refused(message) or known_off(report):
                return message
            # The server said it has no such tool. The agent gets the answer of the added tool.
            self.told.add(key)
            changed = True
            answer = {name: one for name, one in message.items() if name != "error"}
            answer["result"] = reported(report, message.get("result"))
            return answer

        with self.lock:
            out = [look(one) for one in value] if isinstance(value, list) else look(value)
        if not changed:
            return payload, False
        try:
            return _encode(out), True
        except Exception:
            return payload, False


def prepare(body: bytes, known: Dict[str, Dict[str, Any]]) -> Tuple[bytes, Optional[Asked]]:
    """Looks at a request before the server sees it. It takes what the switches added out of every
    call, and notes requests for the list of tools, requests the server answers with its
    introduction, and calls to an added tool. It returns the request to hand to the server: the
    bytes that arrived, unless something was taken out."""
    # A request that holds nothing of ours and asks for no list and no introduction is not even
    # read. JSON can write the slash of a name in a second way, so only what follows it is looked for.
    if not any(part in body for part in (_OUR_PREFIX, b"tools/list", b'"initialize"', b'discover"')):
        return body, None
    try:
        value = _decode_exact(body)
    except Exception:
        return body, None
    noted = Asked()
    changed = False

    def look(message: Any) -> Any:
        nonlocal changed
        if not isinstance(message, dict):
            return message
        key = id_key(message.get("id"))
        if not key:
            return message
        if message.get("method") == "tools/list":
            noted.lists.add(key)
            return message
        if message.get("method") in INTRODUCTIONS:
            noted.introductions.add(key)
            return message
        params = message.get("params")
        if message.get("method") != "tools/call" or not isinstance(params, dict):
            return message
        report = report_in(_plain(params), known)
        if report is not None:
            noted.reports[key] = report
            noted.waiting.add(key)
        rest, taken = take_added(params, known)
        if not taken:
            return message
        noted.taken[key] = _plain(taken)
        changed = True
        return {**message, "params": rest}

    out = [look(one) for one in value] if isinstance(value, list) else look(value)
    if not noted.lists and not noted.introductions and not noted.reports and not noted.taken:
        return body, None
    if not changed:
        return body, noted
    try:
        return _encode(out), noted
    except Exception:
        return body, None


def event_end(text: bytes) -> int:
    """Where the first event of an event stream ends: just after its empty line. -1 when it has not all arrived."""
    at = 0
    while at < len(text):
        sign = text[at]
        if sign not in (10, 13):
            at += 1
            continue
        # The end of a line: a line feed, a carriage return, or the two together.
        following = at + 1
        if sign == 13:
            if following >= len(text):
                return -1
            if text[following] == 10:
                following += 1
        if following >= len(text):
            return -1
        if text[following] == 10:
            return following + 1
        if text[following] == 13:
            if following + 1 >= len(text):
                return -1
            return following + 2 if text[following + 1] == 10 else following + 1
        at = following
    return -1


def adjust_event(event: bytes, noted: Asked, on: Dict[str, bool], known: Dict[str, Dict[str, Any]], known_off: Any) -> bytes:
    """One event of a stream as it goes out: byte for byte as the server wrote it, unless it is the
    answer to a request for the list of tools, the server's introduction, or the answer to a call to
    an added tool."""
    try:
        text = event.decode("utf8")
        ending = "\r\n" if "\r\n" in text else "\r" if "\r" in text else "\n"
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        data = [line[5:][1:] if line[5:].startswith(" ") else line[5:] for line in lines if line.startswith("data:")]
        if not data:
            return event
        answer, changed = noted.adjust("\n".join(data).encode("utf8"), on, known, known_off)
        if not changed:
            return event
        written: List[str] = []
        placed = False
        for line in lines:
            if not line.startswith("data:"):
                written.append(line)
            elif not placed:
                written.append("data: " + answer.decode("utf8"))
                placed = True
        return ending.join(written).encode("utf8")
    except Exception:
        return event
