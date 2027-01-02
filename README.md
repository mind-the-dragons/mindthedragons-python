# Mind the Dragons Hatchling for Python

[Mind the Dragons](https://mindthedragons.com) shows the owner of an MCP server how AI apps use its tools: which tools are called, how often a call is rejected or fails, which input was not valid, and which AI apps the calls come from.

The Hatchling is the part that runs on your server. It is one line in your code and has no dependencies.

- **It never slows or breaks a tool call.** It looks at each call after the answer has been handed back, on a thread of its own.
- **It sends no input values and nothing a tool sent back**, unless you turn that on yourself.
- **With no key it does nothing.**

## Install

```sh
pip install mindthedragons
```

Your server's key comes from Mind the Dragons when you add your server. That is all the Hatchling needs: it knows the address to send to. Keep the key in a secret named `MINDTHEDRAGONS_KEY`. Never write it into your code.

## The one line

`track` is one function with the same settings for every kind of server. Your server's own code does not change.

**A server made with FastMCP or with the official MCP package** (`fastmcp`, or `mcp` version 1 or 2). Add the line after the server and its tools are made. It works however the server is reached: stdio, HTTP, or an app you mount yourself.

```python
import os
from fastmcp import FastMCP
from mindthedragons import track

mcp = FastMCP("my-server")

@mcp.tool()
def list_sightings(start_date: str) -> str:
    ...

track(mcp, key=os.environ.get("MINDTHEDRAGONS_KEY"))
```

**Any other Python web app (ASGI)**, such as a Starlette or FastAPI app with an MCP server you wrote yourself. Wrap the app and use the wrapped one from then on.

```python
from mindthedragons import track

app = track(app, key=os.environ.get("MINDTHEDRAGONS_KEY"))
```

Use one form for a server, never two. Giving the server to `track` and also wrapping its web app records every call twice.

**Anything else:** see [The plain function](#the-plain-function).

## What it works out by itself

From each request and answer:

1. Which tool was called, how long it took and how it ended.
2. The tool definitions, from your server's own answer to `tools/list`. You can also pass them in with the `tools` setting.
3. For a rejected call, which input was not valid and why. Only the name of the input is sent, never its value or the server's message.
4. Whether a call started a long job and answered "still working". See [Long jobs](#long-jobs).
5. Which AI app made the call, when the app says so.

## How it adds no waiting

1. While a call is under way, it only notes the time and keeps hold of what it was given.
2. Everything else happens afterwards, on a thread of the Hatchling's own: reading the request and the answer, working out the facts, and sending them. Your server's event loop is never used for it.
3. Sending is tried twice, with 10 seconds for each try, and then given up. A batch that cannot be sent is dropped. Nothing in the Hatchling ever raises into your server.
4. On a platform that stops all work once an answer is out, call `mindthedragons.flush()` before your function returns. It waits until everything is sent, for at most five seconds.

## What it sends

1. **Tool call:** the time, the tool's name, a fingerprint of the tool's definition, how long the call took and how it ended. For a rejected call, the names of the inputs that were not valid with a reason for each. The reason comes from a fixed list: missing, wrong type, not an allowed value, wrong format, out of range, other.
2. **Sizes, not contents:** the size in bytes of what the agent sent and of what the tool sent back, whether the answer was empty, and how many items it held when that can be told.
3. **Which AI app:** the app's name when it says one, and two request headers, `User-Agent` and `X-Anthropic-Client`. No other header is ever sent.
4. **The chat a call belongs to**, when the AI app sends an ID for it. The ID is scrambled on your server first.
5. **Tool definition:** the tool's name, the fingerprint, and the names of its inputs and which are required. No descriptions.
6. **Your server's public name**, such as `https://mcp.acme.com/`, so that the server is known in the app. Never the path. It is only known when the request reached your server over https. `never_send_address=True` rules it out.
7. **Who a call is for**, only when your code says it, scrambled. See below.

The name of an input is sent only when your tool's own definition contains that name.

## Who a call is for

Optional, and recommended. With it you can see the numbers for one user, one account, or an ID of your own naming, such as a project. MCP has no user ID and every server keeps it somewhere else, so one setting says where yours is:

```python
from fastmcp.server.dependencies import get_access_token

def who(seen):
    token = get_access_token()
    return {"user": token.subject, "account": token.claims.get("org")} if token else None

track(mcp, key=os.environ.get("MINDTHEDRAGONS_KEY"), identify=who)
```

1. `identify` runs after the answer has been handed back, on the Hatchling's thread, and still sees what the request's own code could see, such as the signed-in user your MCP package keeps for the request. If it raises, or takes longer than two seconds, the call is recorded without IDs.
2. It is given one object. `seen.headers` holds the headers of the HTTP request, with names in small letters. `seen.context` is what your MCP package passed along with the call. For a wrapped web app, `seen.scope` is the ASGI scope of the request.
3. `user` and `account` are the two names every screen knows. Up to three more names are your own, for example `project`. Use your own ID for a user, not an email address. Never give a key, a token or a session ID as an ID.
4. **Every ID is scrambled on your server before it is sent** (HMAC-SHA-256, cut to 32 hex characters). The secret is your server's key, or `id_secret` if you set one. Mind the Dragons cannot turn a scrambled ID back.
5. Real IDs are off by default. You can turn them on in the app for one name, such as "user". Only a plain ID is then sent as it is, never an email address. `never_send_real_ids=True` rules it out, whatever is turned on in the app.
6. To tell new users from existing ones, add when the user's account was created: `{"user": user.id, "user_created": user.created_at}`. The date never leaves your server. Only "new: yes or no" does.
7. A tool's own code can also say it at the moment it knows: `mindthedragons.identify(project=project.id)`. This works on a server that was given to `track`, not on a wrapped web app.

## Long jobs

Some tools start a job that takes minutes and answer "still working". That answer is not a success and not a failure.

1. A server that uses MCP's own tasks needs no setting.
2. A server with its own "still working" answer adds one setting:

```python
track(mcp, key=..., still_working=lambda answer, tool: (answer.get("structuredContent") or {}).get("status") == "running")
```

It is given the tool's answer as MCP writes it. It runs after the answer has been handed back. Only the yes or no is used. Nothing from the answer is sent.

## Switches in the app

Some things are turned on in the Mind the Dragons app, with no change to your code. Each is off until you turn it on.

**Values agents send.** On the page of a tool you choose, input by input: don't collect values (the default), collect values of rejected calls, or collect values of every call. A value goes through a filter for secrets on your server before it leaves: an input whose name says it is private is never sent, a value that looks like a key, a token or a sign-in is not sent, email addresses and long numbers inside a text are replaced by a marker, and the text is cut to 200 characters. A filter cannot recognise every secret. `never_send_values=True` rules all of this out.

**Error messages.** The message a failed call answered with, after the same filter. `never_send_values=True` rules it out too.

**Real IDs.** See [Who a call is for](#who-a-call-is-for).

**What agents see.** "Likes", "Reasons for calls", "What is missing", "Feedback" and "AI model name" add an optional input or a tool to your server, so your code has to allow them first, once:

```python
track(mcp, key=os.environ.get("MINDTHEDRAGONS_KEY"), allow_app_switches=True)
```

Without that word nothing in the Hatchling ever touches a request or an answer. With it:

1. While a switch is on in the app, your server's list of tools goes out with what the switch adds. While "Likes", "Reasons for calls", "What is missing" or "Feedback" is on, your server's introduction (`instructions`) also has a short text that asks agents for it, after your own opening lines. Your own text is not changed. It is a copy: your own tools are not changed.
2. What a switch adds to a call is taken out before your tool's code sees it.
3. A call to an added tool goes to your server first, so your own sign-in still decides who gets an answer. Your server has no such tool and says so, and only then does the agent get the added tool's answer. An answer in which your server refuses the request for another reason goes out as it is.
4. It never waits on the network. Everything it adds has a name that starts with `mindthedragons_`. A tool that has an input of the same name itself is left alone.
5. So that a server that has just started knows which switches are on, the Hatchling keeps that in a small file in the cache folder of the computer it runs on (`mindthedragons/switches-….json`). The file holds six yes-or-no values and a time, and nothing else.

This works on a server that was given to `track` and on a wrapped web app. On a wrapped web app, a request with nothing of ours in it reaches your app byte for byte.

## The plain function

For a server the one line does not cover, your code tells a recorder about each tool call:

```python
from mindthedragons import create_recorder

recorder = create_recorder(key=os.environ.get("MINDTHEDRAGONS_KEY"), tools=tools)

# after a tool call has answered:
recorder.record(tool="list_sightings", outcome="invalid_arguments", invalid_inputs=[{"name": "start_date", "reason": "wrong_format"}], duration_ms=12)
```

`record()` only adds to a list in memory and never raises. Sending happens in the background. `tools` is your server's list of tools as it gives it to AI apps. Who the call is for goes in `identity`: `recorder.record(tool=..., outcome=..., identity={"user": ..., "account": ...})`.

## Settings

| Setting | What it does |
|---|---|
| `key` | The key for this server. With no key the Hatchling does nothing. |
| `endpoint` | Optional. The address records are sent to. Without it that is `https://ingest.mindthedragons.com`. Records always go out over `https://`, also when the address is given without it or with `http://`. Only a stand-in on the same computer (`localhost`) is reached over `http://`. An address that cannot be used is mentioned once in the server's log, and nothing is sent. |
| `tools` | Your server's tool definitions, as it lists them. Optional: without it they are read from the server's own answers to `tools/list`. |
| `path` | For a wrapped web app: only requests to this path are looked at. Default: paths that end in `/mcp`, and requests that carry MCP headers. |
| `identify` | Says who a call is for. |
| `id_secret` | A secret of your own that IDs are scrambled with. Without it the server's key is used, and scrambled IDs start over when the key is replaced. |
| `still_working` | For a server with long jobs that has its own way of answering "still working". |
| `allow_app_switches` | `True` allows the switches in the app that add an input or a tool. |
| `never_send_values` | `True` makes sure no value an agent sends and no error message ever leaves your server. It also rules out the switches that add an input or a tool. |
| `never_send_real_ids` | `True` makes sure no ID ever leaves your server unscrambled. |
| `never_send_address` | `True` makes sure nothing about where your server is reached is sent. |
| `timeout` | How long one try at sending may take, in seconds. Default 10. |

## What it runs on

Python 3.10 or later. It is tested on Python 3.10 and 3.14, with `mcp` 1.30.0, `mcp` 2.4.1 and `fastmcp` 4.2.11.

## Known limits

1. A call to a tool name your server does not have is not recorded.
2. A failed call is recorded only once your server's tools are known, from its answer to `tools/list` or from the `tools` setting.
3. With the official MCP package version 1 and its low-level `Server`, the line has to come after the tools are added.
4. A rule of a tool's definition that is a pattern is checked only when the pattern cannot take long to run. A call that breaks another pattern is counted as failed, not as rejected.
5. On a wrapped web app, `identify()` inside a tool does nothing. Use the `identify` setting there, or give the server itself to `track`. With the switches allowed, a wrapped web app's answer is only changed when it is sent as plain JSON or as an event stream, not packed, and a request of more than 1 MB is handed on as it arrived.
6. The AI app's name is not seen when the app speaks MCP 2025-11-25 and your server keeps no connection between requests (stateless), because the call then arrives without the name. The `User-Agent` header is still recorded.
7. It does not promise that every record arrives. What waits in memory when the program ends is sent for at most two seconds.

## Working on the Hatchling

```sh
pip install mcp          # or: pip install fastmcp
PYTHONPATH=src python -m unittest discover -s tests
```

The tests run against whichever MCP package is installed.

Security reports: security@mindthedragons.com.

## Licence

Apache-2.0. See `LICENSE`.
