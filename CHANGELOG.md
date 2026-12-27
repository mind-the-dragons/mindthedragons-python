# Changes

## 0.2.0

- `allow_app_switches=True` allows the switches in the app that add an input or a tool: likes, reasons for calls, AI model name, what is missing and feedback. They work on a server that was given to `track`.

## 0.1.0

The first version.

- The one line, `track`, for servers made with FastMCP or with the official MCP package (version 1 and version 2), and for any other Python web app (ASGI).
- The plain function, `create_recorder`, for every other server.
- `identify`, to say who a call is for. IDs are scrambled on the server before they are sent.
- By default no input value and nothing a tool sent back leaves the server.
