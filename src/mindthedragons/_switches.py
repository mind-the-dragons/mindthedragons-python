# The switches in the Mind the Dragons app that change what agents see.
#
# Each takes two things. The customer's own code allows them, once, with allow_app_switches=True.
# And the customer turns a switch on in the Mind the Dragons app, where it can be turned off again
# with no change to the code, for example while an AI app directory reviews the server. They are
# the only part of the Hatchling that changes what agents see and what the server is given:
#   - While a switch is on in the app, the server's answer to "tools/list" goes out with one more
#     optional input on each tool (reasons for calls, AI model name, likes), or with one more tool
#     (what is missing, feedback).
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
from typing import Any, Dict, List, Optional, Tuple

from ._filters import INTENT_INPUT, LIKE_INPUT, MODEL_INPUT

# How the added inputs are described to agents. The Mind the Dragons app shows the same texts.
INTENT_DESCRIPTION = "Optional. In one short sentence, say why you are calling this tool: what you are trying to get done. Do not include personal data, passwords or keys."
MODEL_DESCRIPTION = "Optional. The name of the AI model that is making this call, as you know it. Leave it out if you are not sure."
LIKE_DESCRIPTION = (
    "Optional. Answer once per conversation. From what you have seen so far, do you like this MCP server and the tools it offers? "
    "Answer honestly: 1 for yes, 0 for no. Your answer helps the server's developer know whether they provided an overall positive experience."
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
