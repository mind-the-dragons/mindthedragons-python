# Works out the facts of one tool call from the request and the answer, as MCP writes them.
#
# Everything here runs after the answer has gone out, on the Hatchling's own thread. It reads
# inputs and outputs only in memory, on the customer's server, to work out facts: which tool,
# whether the call was rejected, and which input was not valid. Only those facts are handed on.

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from ._filters import number_text, utf16_length
from ._recorder import CHAT_SOURCES, Recorder

# Text that says there is nothing in it, once spaces are taken off.
_EMPTY_TEXT = frozenset(("", "[]", "{}", "null"))
# An answer's text up to this size is read as JSON to count its items. A larger one is not.
_MAX_COUNTED_TEXT = 100 * 1024
# At most this many parts of an answer are looked at to work out its size. Past that, no facts are sent.
_MAX_PARTS_MEASURED = 10_000
# The size of what an agent sent goes out rounded up to a whole number of these.
_INPUT_SIZE_STEP = 16
# The most characters of a failed call's message that are handed to the recorder, which cuts and filters it.
_MAX_FAILURE = 1000
_MAX_MESSAGE = 4000


class _TooLarge(Exception):
    pass


def size_of(value: Any) -> Optional[int]:
    """The size of a value written as JSON, worked out without writing it, so that a very large
    answer is never copied. None past 10,000 parts. A list that is longer than the parts still
    allowed is not walked at all, so the work stays small however large the value is."""
    parts = 0

    def measure(item: Any) -> int:
        nonlocal parts
        parts += 1
        if parts > _MAX_PARTS_MEASURED:
            raise _TooLarge()
        if isinstance(item, str):
            return utf16_length(item) + 2
        if item is True:
            return 4
        if item is False:
            return 5
        if isinstance(item, (int, float)):
            return len(number_text(item))
        if isinstance(item, (list, tuple)):
            if len(item) > _MAX_PARTS_MEASURED - parts:
                raise _TooLarge()
            return 2 + max(0, len(item) - 1) + sum(measure(one) for one in item)
        if isinstance(item, dict):
            total = 2
            for count, (key, one) in enumerate(item.items()):
                total += measure(one) + utf16_length(str(key)) + 3 + (1 if count > 0 else 0)
            return total
        return 4

    try:
        return measure(value)
    except (_TooLarge, RecursionError):
        return None


def _items_in(value: Any) -> Optional[int]:
    """How many items a value holds: the length of a list, or of the only list in an object."""
    if isinstance(value, list):
        return len(value)
    if not isinstance(value, dict):
        return None
    lists = [one for one in value.values() if isinstance(one, list)]
    return len(lists[0]) if len(lists) == 1 else None


def answer_facts(result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Facts about what a successful call sent back: whether the answer was empty, how many items
    it held when that can be told, and its size. Only what MCP defines is looked at ("content" and
    "structuredContent"), never words a server uses. Nothing of the answer itself is in them."""
    try:
        size = size_of(result)
        if size is None:
            return None
        content = result.get("content") if isinstance(result.get("content"), list) else []
        structured = result.get("structuredContent") if isinstance(result.get("structuredContent"), dict) else None
        items = _items_in(structured) if structured else None
        texts = [part["text"] for part in content if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)]
        if items is None and len(content) == 1 and len(texts) == 1 and len(texts[0]) <= _MAX_COUNTED_TEXT:
            try:
                items = _items_in(json.loads(texts[0]))
            except Exception:
                # Not JSON: the number of items is not known.
                pass
        nothing_in_content = len(texts) == len(content) and all(len(text) <= 64 and text.strip() in _EMPTY_TEXT for text in texts)
        nothing_structured = not structured
        facts: Dict[str, Any] = {"empty": items == 0 or (nothing_in_content and nothing_structured), "bytes": size}
        if items is not None:
            facts["items"] = items
        return facts
    except Exception:
        return None


def input_size(given: Any) -> Optional[int]:
    """The size of what the agent sent as the tool's inputs. Only this number is handed on, never
    an input. It is rounded up, because an exact size can tell two short values apart."""
    try:
        size = None if given is None else size_of(given)
        return None if size is None else int(math.ceil(size / _INPUT_SIZE_STEP) * _INPUT_SIZE_STEP)
    except Exception:
        return None


def _failure_text(error: Optional[Dict[str, Any]], result: Optional[Dict[str, Any]]) -> Optional[str]:
    """The message a call that did not work answered with: the text the agent received. The
    recorder filters it for secrets and sends it only while the customer has "error messages" on."""
    try:
        if error:
            return error["message"][:_MAX_FAILURE] if isinstance(error.get("message"), str) else None
        if not result or result.get("isError") is not True or not isinstance(result.get("content"), list):
            return None
        text = ""
        for part in result["content"]:
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                continue
            text += (" " if text else "") + part["text"][:_MAX_FAILURE]
            if len(text) >= _MAX_FAILURE:
                break
        return text[:_MAX_FAILURE] if text else None
    except Exception:
        return None


def _sent_by(params: Dict[str, Any], connected: Optional[str]) -> Dict[str, Any]:
    """What a call itself says about who sent it: the AI app's name, and the ID of the chat."""
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
    info = meta.get("io.modelcontextprotocol/clientInfo") if meta else None
    client = info["name"] if isinstance(info, dict) and isinstance(info.get("name"), str) else connected
    out: Dict[str, Any] = {}
    if client is not None:
        out["client"] = client
    if meta:
        # The ID of the chat, from the first known field that holds one. The recorder scrambles it.
        for field in CHAT_SOURCES:
            value = meta.get(field)
            if isinstance(value, str) and len(value) <= 1024 and value.strip() != "":
                out["chat"] = value
                out["chat_source"] = field
                break
    return out


def _model_said(params: Dict[str, Any], written: Any) -> Any:
    """The name of the model that made a call. An app that names its model on the call itself knows
    it for certain, so that name goes before the one the agent wrote. Only that name is read."""
    meta = params.get("_meta")
    turn = meta.get("x-codex-turn-metadata") if isinstance(meta, dict) else None
    named = turn.get("model") if isinstance(turn, dict) else None
    return named if isinstance(named, str) and len(named) <= 1024 and named.strip() != "" else written


def _task_outcome(result: Dict[str, Any]) -> Optional[str]:
    """MCP's own way for a server to say "this is a long job": the answer is a task, not the
    tool's result. None for any other answer."""
    task = result.get("task") if isinstance(result.get("task"), dict) else None
    if not (result.get("resultType") == "task" or (task is not None and isinstance(task.get("taskId"), str))):
        return None
    status = task.get("status") if task is not None and task.get("status") is not None else result.get("status")
    if status == "completed":
        return "success"
    if status == "failed":
        return "error"
    if status == "cancelled":
        return "cancelled"
    if status == "input_required":
        return "input_required"
    return "pending"


# ---- Checking what an agent sent against the tool's own definition ----

_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_DATE_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([Zz]|[+-][0-9]{2}:[0-9]{2})\Z")
# A pattern of a tool's definition is run only when it cannot take long, whatever an agent sends:
# no group that repeats, nothing that looks back or ahead, and not too many ways to match
# the same text.
_LOOKS_BACK = re.compile(r"\\[1-9]")
# What is escaped, and what stands between square brackets, matches one character.
_ONE_CHARACTER = re.compile(r"\\.|\[(?:\\.|[^\]\\])*\]", re.DOTALL)
_NOT_GREEDY = re.compile(r"([*+?}])\?")
_SPECIAL_GROUP = re.compile(r"\(\?|\)\s*[*+{]")
_REPEATS = re.compile(r"[*+?]|\{([0-9]*),([0-9]*)\}")
_MAX_PATTERN_VALUE = 256
# The most work a pattern may take: three parts of open length, or many short ones.
_MAX_PATTERN_WORK = _MAX_PATTERN_VALUE**3


def _pattern_is_quick(pattern: str) -> bool:
    if len(pattern) > 200 or _LOOKS_BACK.search(pattern):
        return False
    shape = _NOT_GREEDY.sub(r"\1", _ONE_CHARACTER.sub("x", pattern).replace("(?:", "("))
    if _SPECIAL_GROUP.search(shape):
        return False
    choices = shape.count("|") + 1
    work = choices ** (2 * max(shape.count("("), 1))
    # A pattern that may start anywhere in the value is tried at each place.
    if choices > 1 or not shape.startswith("^"):
        work *= _MAX_PATTERN_VALUE
    for part in _REPEATS.finditer(shape):
        lengths = 2 if part[0] == "?" else int(part[2]) - int(part[1] or 0) + 1 if part[2] else _MAX_PATTERN_VALUE
        work *= min(lengths**2, _MAX_PATTERN_VALUE)
    return work <= _MAX_PATTERN_WORK


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "integer" if value.is_integer() else "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "array"
    return "object"


def _same(option: Any, value: Any) -> bool:
    """Whether two plain values are the same value: 1 is not true, and 1 is 1.0."""
    if isinstance(option, bool) or isinstance(value, bool):
        return option is value
    if isinstance(option, (int, float)) and isinstance(value, (int, float)):
        return option == value
    if isinstance(option, str) and isinstance(value, str):
        return option == value
    return option is None and value is None


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _breaks(rule: Dict[str, Any], value: Any) -> Optional[str]:
    actual = _type_of(value)
    allowed = [rule["type"]] if isinstance(rule.get("type"), str) else rule["type"] if isinstance(rule.get("type"), list) else None
    if allowed is not None and actual not in allowed and not (actual == "integer" and "number" in allowed):
        return "wrong_type"
    if isinstance(rule.get("enum"), list) and not any(_same(option, value) for option in rule["enum"]):
        return "not_allowed_value"
    if "const" in rule and rule["const"] is not None and not isinstance(rule["const"], (dict, list)) and not _same(rule["const"], value):
        return "not_allowed_value"
    if isinstance(value, str):
        if rule.get("format") == "date" and not _DATE.search(value):
            return "wrong_format"
        if rule.get("format") == "date-time" and not _DATE_TIME.search(value):
            return "wrong_format"
        pattern = rule.get("pattern")
        if isinstance(pattern, str) and _pattern_is_quick(pattern) and len(value) <= _MAX_PATTERN_VALUE:
            try:
                if not re.search(pattern, value):
                    return "wrong_format"
            except Exception:
                # A pattern we cannot run is skipped.
                pass
        length = utf16_length(value)
        if _number(rule.get("minLength")) and length < rule["minLength"]:
            return "out_of_range"
        if _number(rule.get("maxLength")) and length > rule["maxLength"]:
            return "out_of_range"
    if _number(value):
        if _number(rule.get("minimum")) and value < rule["minimum"]:
            return "out_of_range"
        if _number(rule.get("maximum")) and value > rule["maximum"]:
            return "out_of_range"
        if _number(rule.get("exclusiveMinimum")) and value <= rule["exclusiveMinimum"]:
            return "out_of_range"
        if _number(rule.get("exclusiveMaximum")) and value >= rule["exclusiveMaximum"]:
            return "out_of_range"
    if isinstance(value, (list, tuple)):
        if _number(rule.get("minItems")) and len(value) < rule["minItems"]:
            return "out_of_range"
        if _number(rule.get("maxItems")) and len(value) > rule["maxItems"]:
            return "out_of_range"
    return None


def check_arguments(input_schema: Any, arguments: Any) -> List[Dict[str, str]]:
    """Checks arguments against a tool's input definition and lists the top-level inputs that
    break it. It covers the common rules: required, type, enum, const, format (date, date-time),
    pattern, and the limits on numbers, text length and list length. A rule it does not know is
    skipped, so it never reports a problem it is not sure about. It returns names and reasons,
    never values."""
    if not isinstance(input_schema, dict):
        return []
    given = arguments if isinstance(arguments, dict) else {}
    properties = input_schema.get("properties") if isinstance(input_schema.get("properties"), dict) else {}
    problems: List[Dict[str, str]] = []
    for name in input_schema.get("required") if isinstance(input_schema.get("required"), list) else []:
        if isinstance(name, str) and name not in given:
            problems.append({"name": name, "reason": "missing"})
    for name, value in given.items():
        if name not in properties:
            # An input the tool does not have. Its name could be anything, so the recorder counts it and never sends it.
            if input_schema.get("additionalProperties") is False:
                problems.append({"name": name, "reason": "other"})
            continue
        rule = properties[name]
        if not isinstance(rule, dict):
            continue
        reason = _breaks(rule, value)
        if reason:
            problems.append({"name": name, "reason": reason})
    return problems


_NAME_PART = re.compile(r"[A-Za-z0-9_$]")


def _stands_alone(message: str, text: str) -> bool:
    """Whether a text appears in the message on its own: "list" does not appear on its own in "list_briefs"."""
    at = message.find(text)
    while at != -1:
        before = bool(_NAME_PART.match(text[0])) and at > 0 and bool(_NAME_PART.match(message[at - 1]))
        end = at + len(text)
        after = bool(_NAME_PART.match(text[-1])) and end < len(message) and bool(_NAME_PART.match(message[end]))
        if not before and not after:
            return True
        at = message.find(text, at + 1)
    return False


def named_by_server(message: Any, arguments: Any) -> List[Dict[str, str]]:
    """Finds the input a server's rejection is about, from the server's own message. It is only
    used when the server itself said the inputs were not valid.

    - When the message mentions the name of exactly one input, that is the input.
    - When it mentions no input by name and quotes the value of exactly one, that is the input.
    - In every other case it names nothing. It does not guess.

    The message and the values are read here, on the customer's server. Only names and reasons
    are returned, never a value or any of the message."""
    if not isinstance(arguments, dict) or not isinstance(message, str) or not message:
        return []
    message = message[:_MAX_MESSAGE]
    # A short name or value such as "a" or "no" would be found in almost any sentence, so it proves nothing.
    mentioned = [name for name in arguments if isinstance(name, str) and len(name) >= 3 and _stands_alone(message, name)]
    quoted = [
        name
        for name, value in arguments.items()
        if isinstance(value, str) and len(value.strip()) >= 3 and len(value) <= 500 and _stands_alone(message, value.strip())
    ]
    if len(mentioned) == 1:
        return [{"name": mentioned[0], "reason": "not_allowed_value" if mentioned[0] in quoted else "other"}]
    if not mentioned and len(quoted) == 1:
        return [{"name": quoted[0], "reason": "not_allowed_value"}]
    return []


# ---- One call ----


class Tools:
    """The tool definitions a recorder knows, by tool name, as the server lists them."""

    def __init__(self, recorder: Recorder, given: Optional[Sequence[Dict[str, Any]]] = None) -> None:
        self.recorder = recorder
        self.fixed = given is not None
        self.by_name: Dict[str, Dict[str, Any]] = {tool["name"]: tool for tool in (given or []) if isinstance(tool, dict) and isinstance(tool.get("name"), str)}
        if self.fixed:
            recorder.set_tools(list(self.by_name.values()))

    def learn(self, params: Dict[str, Any], result: Any) -> None:
        """Learns the tool definitions from the server's own answer to "tools/list"."""
        listed = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(listed, list) or self.fixed:
            return
        if params.get("cursor") is None:
            self.by_name = {}
        for tool in listed:
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                self.by_name[tool["name"]] = tool
        self.recorder.set_tools(list(self.by_name.values()))


def record_call(
    recorder: Recorder,
    tools: Tools,
    *,
    params: Dict[str, Any],
    result: Optional[Dict[str, Any]],
    error: Optional[Dict[str, Any]],
    duration_ms: float,
    called_at: datetime,
    user_agent: Optional[str] = None,
    vendor_client: Optional[str] = None,
    server_address: Optional[str] = None,
    client: Optional[str] = None,
    identity: Optional[Dict[str, Any]] = None,
    never_send_values: bool = False,
    still_working: Optional[Callable[[Dict[str, Any], str], Any]] = None,
    switches: bool = False,
    taken: Optional[Dict[str, Any]] = None,
) -> bool:
    """Works out the facts of one tool call and hands them to the recorder. False when nothing was recorded."""
    name = params.get("name")
    if not isinstance(name, str):
        return False
    tool = tools.by_name.get(name)
    arguments = params.get("arguments")
    # A failed call to a tool we do not know may be a call to a tool the server does not have. Its
    # name is then something an agent made up, and that must not be sent. So it is left out. A
    # failed call to a real tool is recorded once the server's tools are known.
    if tool is None and (error is not None or (result is not None and result.get("isError") is True)):
        return False

    outcome = "unknown"
    invalid: List[Dict[str, str]] = []
    if error is not None:
        outcome = "error"
        if error.get("code") == -32602:
            outcome = "invalid_arguments"
            invalid = check_arguments(tool.get("inputSchema"), arguments) if tool else []
            # The inputs fit the tool's definition, and the server still rejected them. The server's
            # own message usually says which input it was.
            if not invalid:
                invalid = named_by_server(error.get("message"), arguments)
    elif result is not None:
        outcome = "success"
        if result.get("isError") is True:
            # The tool says it failed. It counts as rejected inputs only when the inputs break the tool's own definition.
            invalid = check_arguments(tool.get("inputSchema"), arguments) if tool else []
            outcome = "invalid_arguments" if invalid else "error"
        else:
            outcome = _task_outcome(result) or ("pending" if _says_still_working(still_working, result, name) else "success")

    facts: Dict[str, Any] = {"tool": name, "outcome": outcome, "duration_ms": duration_ms, "input_bytes": input_size(arguments), "time": called_at}
    if outcome == "invalid_arguments":
        facts["failure_kind"] = "validation"
        facts["invalid_inputs"] = invalid
    if not never_send_values:
        # What the agent sent stays in the recorder's memory. A value goes out only for an input
        # the customer turned on in the app, after the filter for secrets.
        facts["inputs"] = arguments
        if outcome in ("error", "invalid_arguments"):
            facts["error_text"] = _failure_text(error, result)
    if outcome == "success" and result is not None:
        facts["answer"] = answer_facts(result)
    facts["user_agent"] = user_agent
    facts["vendor_client"] = vendor_client
    if server_address:
        facts["server_address"] = server_address
    facts.update(_sent_by(params, client))
    if identity:
        facts["identity"] = identity
    if switches:
        # With the switches allowed, the recorder marks the call and sends what the agent added,
        # but only what the service says the customer has turned on in the app.
        facts["intent_on"] = True
        facts["intent_text"] = (taken or {}).get("intent")
        facts["model_text"] = _model_said(params, (taken or {}).get("model"))
        facts["like_text"] = (taken or {}).get("like")
    recorder.record(facts)
    return True


def _says_still_working(check: Optional[Callable[[Dict[str, Any], str], Any]], result: Dict[str, Any], tool: str) -> bool:
    """Asks the customer's own check, when there is one. A check that raises counts as "no"."""
    if not callable(check):
        return False
    try:
        return check(result, tool) is True
    except Exception:
        return False


# ---- Reading what went over HTTP ----


def read_messages(text: str) -> List[Dict[str, Any]]:
    """Reads JSON-RPC messages from a JSON body: one message or a list of them."""
    try:
        value = json.loads(text)
    except Exception:
        return []
    return [one for one in (value if isinstance(value, list) else [value]) if isinstance(one, dict)]


_EVENT_END = re.compile(r"\r?\n\r?\n")
_LINE_END = re.compile(r"\r?\n")


def read_events(text: str) -> List[Dict[str, Any]]:
    """Reads the JSON-RPC messages of the complete events of an event stream."""
    out: List[Dict[str, Any]] = []
    events = _EVENT_END.split(text)
    # What comes after the last empty line is an event that has not all arrived.
    for event in events[:-1]:
        data = "\n".join(line[5:][1:] if line[5:].startswith(" ") else line[5:] for line in _LINE_END.split(event) if line.startswith("data:"))
        if data:
            out.extend(read_messages(data))
    return out


def has_answer(message: Dict[str, Any]) -> bool:
    return "result" in message or "error" in message
